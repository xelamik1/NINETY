-- NINETY "brain" schema v1 (roadmap step P0.2).
-- Source of truth for both Supabase Postgres and the local test mirror.
-- Rules: evidence and forecasts are append-only; reference/status tables are
-- mutable only where noted. RLS is enabled with NO public policies, so only the
-- server-side secret key can read or write. Unknown values are NULL, never 0.

-- ---------- helper functions ----------

create or replace function public.forbid_change() returns trigger
language plpgsql set search_path = '' as $$
begin
  raise exception 'append-only table %: % is not allowed', tg_table_name, tg_op;
end $$;

-- Storage watch (C11): database and per-table sizes in bytes, for `python -m ninety storage`.
create or replace function public.storage_report() returns jsonb
language sql stable set search_path = '' as $$
  select jsonb_build_object(
    'database_bytes', pg_catalog.pg_database_size(current_database()),
    'tables', (select jsonb_object_agg(relname, pg_catalog.pg_total_relation_size(relid))
               from pg_catalog.pg_stat_user_tables where schemaname = 'public'));
$$;
revoke execute on function public.storage_report() from public, anon, authenticated;

-- Allows UPDATE only when every column except the listed mutable ones is unchanged.
create or replace function public.only_mutable_columns() returns trigger
language plpgsql set search_path = '' as $$
declare
  mutable text[] := tg_argv;
  o jsonb := to_jsonb(old);
  n jsonb := to_jsonb(new);
  k text;
begin
  if tg_op = 'DELETE' then
    raise exception 'table %: DELETE is not allowed', tg_table_name;
  end if;
  for k in select jsonb_object_keys(o) loop
    if not (k = any(mutable)) and (o -> k) is distinct from (n -> k) then
      raise exception 'table %: column % is immutable', tg_table_name, k;
    end if;
  end loop;
  return new;
end $$;

-- ---------- reference ----------

create table if not exists public.leagues (
  league_id text primary key,              -- NBA, MLB, WNBA, EPL, LALIGA, BUNDESLIGA
  sport text not null,                     -- basketball, baseball, soccer
  name text not null,
  rules jsonb not null default '{}'::jsonb, -- e.g. regulation minutes, extra-time rules
  created_at timestamptz not null default now()
);

create table if not exists public.teams (
  team_id text primary key,                -- e.g. nba:team:BOS
  league_id text not null references public.leagues(league_id),
  name text not null,
  abbrev text,
  provider_ids jsonb not null default '{}'::jsonb,  -- {"espn": "2", "kalshi": "BOS", ...}
  active boolean not null default true,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.players (
  player_id text primary key,              -- e.g. espn:nba:player:3112335
  league_id text not null references public.leagues(league_id),
  name text not null,
  position text,
  provider_ids jsonb not null default '{}'::jsonb,
  last_team_id text references public.teams(team_id),   -- as last OBSERVED, not a roster claim
  last_seen_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

-- ---------- evidence (append-only) ----------

-- One row per observation of a game; the latest observed_at is the current view.
create table if not exists public.games (
  id text primary key,                     -- hash of the observation
  game_id text not null,                   -- stable game identity, e.g. espn:nba:game:401...
  league_id text not null references public.leagues(league_id),
  season text,
  phase text,                              -- regular, postseason, preseason
  scheduled_at timestamptz not null,
  home_id text not null references public.teams(team_id),
  away_id text not null references public.teams(team_id),
  status text not null,                    -- scheduled, live, final, postponed, cancelled, delayed, unknown
  home_score integer,
  away_score integer,
  period integer,
  clock text,
  venue jsonb,
  neutral_site boolean,
  game_number integer,                     -- MLB doubleheaders
  source text not null,
  source_published_at timestamptz,
  observed_at timestamptz not null,
  raw jsonb,
  created_at timestamptz not null default now()
);
create index if not exists games_game_observed on public.games (game_id, observed_at desc);
create index if not exists games_league_sched on public.games (league_id, scheduled_at);
create index if not exists games_home on public.games (home_id);
create index if not exists games_away on public.games (away_id);
create index if not exists games_league_created on public.games (league_id, created_at);       -- cache sync (A7)

create table if not exists public.team_records (
  id text primary key,
  team_id text not null references public.teams(team_id),
  season text not null,
  wins integer, losses integer, ties integer,
  home_wins integer, home_losses integer, away_wins integer, away_losses integer,
  conference_rank integer, league_rank integer,
  extra jsonb not null default '{}'::jsonb,
  source text not null,
  observed_at timestamptz not null,
  created_at timestamptz not null default now()
);
create index if not exists team_records_team_observed on public.team_records (team_id, observed_at desc);

create table if not exists public.player_game_logs (
  id text primary key,
  game_id text not null,
  player_id text not null references public.players(player_id),
  team_id text not null references public.teams(team_id),
  starter boolean,
  did_not_play boolean,
  minutes_seconds integer,
  minutes_precision text,                  -- seconds, minutes, null
  stats jsonb not null default '{}'::jsonb, -- {"pts":..,"reb":..} null = unknown
  source text not null,
  observed_at timestamptz not null,
  created_at timestamptz not null default now()
);
create index if not exists pgl_player on public.player_game_logs (player_id, game_id);
create index if not exists pgl_game on public.player_game_logs (game_id);
create index if not exists pgl_team on public.player_game_logs (team_id);
create index if not exists pgl_team_created on public.player_game_logs (team_id, created_at);   -- cache sync (A7)

-- One row per observation of a team's match stats (soccer: corners, shots, possession; B12).
create table if not exists public.team_game_stats (
  id text primary key,
  game_id text not null,
  team_id text not null references public.teams(team_id),
  league_id text not null references public.leagues(league_id),
  stats jsonb not null default '{}'::jsonb, -- {"corners": 8, "shots": 22, ...} missing key = unknown
  source text not null,
  observed_at timestamptz not null,
  created_at timestamptz not null default now()
);
create index if not exists tgs_game on public.team_game_stats (game_id);
create index if not exists tgs_league_created on public.team_game_stats (league_id, created_at);

-- The availability snapshot (injuries, starters) a forecast saw, stored once per game per content (C11b).
create table if not exists public.forecast_contexts (
  context_id text primary key,             -- ctx:<hash of who is listed with which status + starters>
  game_id text not null,
  body jsonb not null,                     -- the packet's availability as seen at the cutoff
  created_at timestamptz not null default now()
);
create index if not exists contexts_game on public.forecast_contexts (game_id);

create table if not exists public.availability (
  id text primary key,
  league_id text not null references public.leagues(league_id),
  game_id text,
  player_id text references public.players(player_id),
  team_id text references public.teams(team_id),
  status text not null,                    -- out, doubtful, questionable, probable, available, starting, unknown
  detail text,
  source text not null,                    -- espn_unofficial, nba_official_report, team_announcement
  source_published_at timestamptz,
  observed_at timestamptz not null,
  raw jsonb,
  created_at timestamptz not null default now()
);
create index if not exists availability_player_observed on public.availability (player_id, observed_at desc);
create index if not exists availability_game on public.availability (game_id);
create index if not exists availability_team on public.availability (team_id);
create index if not exists availability_league on public.availability (league_id);

create table if not exists public.price_snapshots (
  id text primary key,
  venue text not null,                     -- kalshi, polymarket_us, bet365_manual, odds_api
  instrument text not null,
  league_id text references public.leagues(league_id),
  game_id text,
  match_status text not null,              -- matched, unmatched, ambiguous
  market_type text,                        -- moneyline, total, spread, player_points, ...
  selection text,                          -- team_id, over, under
  player_id text references public.players(player_id),
  line numeric,
  yes_bid numeric, yes_ask numeric, no_bid numeric, no_ask numeric,
  depth jsonb,
  fees jsonb,
  rules jsonb,
  source_time timestamptz,
  observed_at timestamptz not null,
  raw jsonb,
  created_at timestamptz not null default now()
);
create index if not exists prices_game_observed on public.price_snapshots (game_id, observed_at desc);
create index if not exists prices_instrument on public.price_snapshots (venue, instrument, observed_at desc);
create index if not exists prices_league on public.price_snapshots (league_id);
create index if not exists prices_player on public.price_snapshots (player_id);

create table if not exists public.results (
  id text primary key,
  game_id text not null,
  league_id text not null references public.leagues(league_id),
  status text not null,                    -- final, cancelled, postponed, unresolved
  home_score integer,
  away_score integer,
  revision text not null,                  -- provider revision / correction counter
  details jsonb not null default '{}'::jsonb,
  source text not null,
  observed_at timestamptz not null,
  created_at timestamptz not null default now()
);
create index if not exists results_game on public.results (game_id, observed_at desc);
create index if not exists results_league on public.results (league_id);

-- ---------- models & prompts (status columns mutable) ----------

create table if not exists public.model_versions (
  version_id text primary key,
  league_id text not null references public.leagues(league_id),
  kind text not null,                      -- elo, totals, joint, minutes, props_points, ...
  params jsonb not null,
  trained_through timestamptz,
  training jsonb not null default '{}'::jsonb,   -- folds, data hashes
  metrics jsonb not null default '{}'::jsonb,
  code_hash text,
  status text not null default 'challenger',     -- challenger, champion, retired, rejected
  approved_by text,
  approved_at timestamptz,
  created_at timestamptz not null default now()
);

create table if not exists public.ratings (
  id text primary key,
  league_id text not null references public.leagues(league_id),
  team_id text not null references public.teams(team_id),
  as_of timestamptz not null,
  model_version text not null references public.model_versions(version_id),
  rating numeric,
  off_rating numeric,
  def_rating numeric,
  pace numeric,
  games_played integer,
  extra jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now()
);
create index if not exists ratings_team_asof on public.ratings (team_id, as_of desc);
create index if not exists ratings_league on public.ratings (league_id);
create index if not exists ratings_model on public.ratings (model_version);

create table if not exists public.prompt_versions (
  prompt_hash text primary key,
  layer text not null,                     -- base, role, sport, market, team, player, assembled
  key text not null,                       -- e.g. nba, props_points, team:nba:team:BOS, R2
  body text not null,
  parent_hash text,
  status text not null default 'draft',    -- draft, active, retired
  eval_score jsonb,
  created_at timestamptz not null default now()
);
create index if not exists prompt_layer_key on public.prompt_versions (layer, key);

-- ---------- the BEFORE slot ----------

create table if not exists public.forecasts (
  forecast_id text primary key,
  run_id text,
  game_id text not null,
  league_id text not null references public.leagues(league_id),
  horizon text not null,                   -- pregame_early, pregame_t60, ...
  market_type text not null,               -- moneyline, total, player_points, ...
  selection text not null,                 -- team_id, over, under
  player_id text references public.players(player_id),
  line numeric,
  probability numeric not null check (probability >= 0 and probability <= 1),
  push_probability numeric check (push_probability >= 0 and push_probability <= 1),
  distribution jsonb,
  model_version text not null references public.model_versions(version_id),
  inputs jsonb not null,                   -- exactly what the model saw
  inputs_hash text not null,
  missing jsonb not null default '[]'::jsonb,
  price_snapshot_id text references public.price_snapshots(id),
  market_probability numeric,
  edge numeric,
  decision text,                           -- research, value_candidate, pass
  pass_reasons jsonb not null default '[]'::jsonb,
  reasoning text,
  reasoning_json jsonb,
  prompt_hash text references public.prompt_versions(prompt_hash),
  ai_model text,
  cutoff_at timestamptz not null,
  made_at timestamptz not null,
  scheduled_at timestamptz not null,
  created_at timestamptz not null default now(),
  check (made_at < scheduled_at)           -- a BEFORE row must be made before the game
);
create index if not exists forecasts_game on public.forecasts (game_id, market_type);
create index if not exists forecasts_player on public.forecasts (player_id);
create index if not exists forecasts_league on public.forecasts (league_id);
create index if not exists forecasts_model on public.forecasts (model_version);
create index if not exists forecasts_price on public.forecasts (price_snapshot_id);
create index if not exists forecasts_prompt on public.forecasts (prompt_hash);

-- ---------- the AFTER slot ----------

create table if not exists public.reviews (
  review_id text primary key,
  forecast_id text not null references public.forecasts(forecast_id),
  result_id text not null references public.results(id),
  outcome text not null,                   -- win, loss, push, void, unresolved
  probability_of_outcome numeric,
  log_loss numeric,
  brier numeric,
  crps numeric,
  error_class text,                        -- data, opportunity, rate_model, late_info, variance, settlement
  metrics jsonb not null default '{}'::jsonb,
  ai_review jsonb,
  prompt_hash text references public.prompt_versions(prompt_hash),
  reviewer_version text not null,
  created_at timestamptz not null default now()
);
create index if not exists reviews_forecast on public.reviews (forecast_id);
create index if not exists reviews_result on public.reviews (result_id);
create index if not exists reviews_prompt on public.reviews (prompt_hash);

-- ---------- learning ----------

create table if not exists public.lessons (
  lesson_id text primary key,
  league_id text references public.leagues(league_id),
  scope text not null,                     -- league, market, team, player
  scope_key text,
  statement text not null,
  evidence jsonb not null,                 -- segment, n, effect, interval
  status text not null default 'hypothesis', -- hypothesis, confirmed, rejected, retired
  tested_on jsonb,
  prompt_injectable boolean not null default false,
  created_by text not null,                -- rule, ai:<model>
  decided_at timestamptz,
  created_at timestamptz not null default now()
);

create table if not exists public.experiments (
  experiment_id text primary key,
  league_id text references public.leagues(league_id),
  hypothesis text not null,
  design jsonb not null,
  result jsonb,
  decision text,                           -- pending, accepted, rejected
  decided_at timestamptz,
  created_at timestamptz not null default now()
);

create table if not exists public.links (
  from_id text not null,
  to_id text not null,
  relation text not null,                  -- about_team, about_player, derived_from, supports, contradicts
  created_at timestamptz not null default now(),
  primary key (from_id, to_id, relation)
);
create index if not exists links_to on public.links (to_id);

-- ---------- operations ----------

create table if not exists public.runs (
  run_id text primary key,
  command text not null,
  args jsonb not null default '{}'::jsonb,
  started_at timestamptz not null,
  finished_at timestamptz,
  status text not null default 'running',  -- running, ok, partial, failed
  counts jsonb not null default '{}'::jsonb,
  errors jsonb not null default '[]'::jsonb,
  cost_usd numeric not null default 0,
  created_at timestamptz not null default now()
);

create table if not exists public.ai_calls (
  call_id text primary key,
  run_id text references public.runs(run_id),
  provider text not null,
  model text not null,
  role text,
  prompt_hash text references public.prompt_versions(prompt_hash),
  tokens_in integer,
  tokens_out integer,
  cost_usd numeric,
  status text not null,                    -- reserved, ok, failed, rejected_by_validator
  latency_ms integer,
  created_at timestamptz not null default now()
);
create index if not exists ai_calls_created on public.ai_calls (created_at);
create index if not exists ai_calls_run on public.ai_calls (run_id);
create index if not exists ai_calls_prompt on public.ai_calls (prompt_hash);

create index if not exists teams_league on public.teams (league_id);
create index if not exists players_league on public.players (league_id);
create index if not exists players_team on public.players (last_team_id);
create index if not exists model_versions_league on public.model_versions (league_id, kind);
create index if not exists lessons_league on public.lessons (league_id, status);
create index if not exists experiments_league on public.experiments (league_id);

-- ---------- triggers ----------
-- create or replace (no DROP) so re-running is safe and Supabase does not flag it as destructive.

do $$
declare t text;
begin
  foreach t in array array['games','team_records','player_game_logs','availability',
                           'price_snapshots','results','ratings','forecasts','reviews',
                           'ai_calls','links','team_game_stats','forecast_contexts'] loop
    execute format('create or replace trigger %I_append_only before update or delete on public.%I
                    for each row execute function public.forbid_change()', t, t);
  end loop;
end $$;

create or replace trigger model_versions_status_only before update or delete on public.model_versions
  for each row execute function public.only_mutable_columns('status', 'approved_by', 'approved_at', 'metrics');

create or replace trigger prompt_versions_status_only before update or delete on public.prompt_versions
  for each row execute function public.only_mutable_columns('status', 'eval_score');

create or replace trigger lessons_status_only before update or delete on public.lessons
  for each row execute function public.only_mutable_columns('status', 'tested_on', 'prompt_injectable', 'decided_at');

create or replace trigger experiments_status_only before update or delete on public.experiments
  for each row execute function public.only_mutable_columns('result', 'decision', 'decided_at');

create or replace trigger runs_finish_only before update or delete on public.runs
  for each row execute function public.only_mutable_columns('finished_at', 'status', 'counts', 'errors', 'cost_usd');

-- ---------- row level security: on, no public policies ----------

do $$
declare t text;
begin
  foreach t in array array['leagues','teams','players','games','team_records','player_game_logs',
                           'availability','price_snapshots','results','model_versions','ratings',
                           'prompt_versions','forecasts','reviews','lessons','experiments','links',
                           'runs','ai_calls','team_game_stats','forecast_contexts'] loop
    execute format('alter table public.%I enable row level security', t);
  end loop;
end $$;

-- ---------- seed reference rows ----------

insert into public.leagues (league_id, sport, name, rules) values
  ('NBA', 'basketball', 'National Basketball Association', '{"regulation_team_minutes": 240, "ties": false}'),
  ('WNBA', 'basketball', 'Women''s National Basketball Association', '{"regulation_team_minutes": 200, "ties": false}'),
  ('MLB', 'baseball', 'Major League Baseball', '{"innings": 9, "ties": false}'),
  ('EPL', 'soccer', 'Premier League', '{"minutes": 90, "ties": true}'),
  ('LALIGA', 'soccer', 'La Liga', '{"minutes": 90, "ties": true}'),
  ('BUNDESLIGA', 'soccer', 'Bundesliga', '{"minutes": 90, "ties": true}'),
  ('LIGUE1', 'soccer', 'Ligue 1', '{"minutes": 90, "ties": true}'),
  ('MLS', 'soccer', 'Major League Soccer', '{"minutes": 90, "ties": true, "playoffs": true, "relegation": false}'),
  ('UCL', 'soccer', 'UEFA Champions League', '{"minutes": 90, "ties": true, "knockout_extra_time": true, "settle_on": "90_minutes_unless_market_rules_say_otherwise"}'),
  ('UEL', 'soccer', 'UEFA Europa League', '{"minutes": 90, "ties": true, "knockout_extra_time": true, "settle_on": "90_minutes_unless_market_rules_say_otherwise"}'),
  ('UECL', 'soccer', 'UEFA Conference League', '{"minutes": 90, "ties": true, "knockout_extra_time": true, "settle_on": "90_minutes_unless_market_rules_say_otherwise"}'),
  ('SERIEA', 'soccer', 'Serie A', '{"minutes": 90, "ties": true, "data_only": true}'),
  ('PRIMEIRA', 'soccer', 'Primeira Liga', '{"minutes": 90, "ties": true, "data_only": true}'),
  ('EREDIVISIE', 'soccer', 'Eredivisie', '{"minutes": 90, "ties": true, "data_only": true}'),
  ('BELPRO', 'soccer', 'Belgian Pro League', '{"minutes": 90, "ties": true, "data_only": true}'),
  ('SUPERLIG', 'soccer', 'Turkish Super Lig', '{"minutes": 90, "ties": true, "data_only": true}'),
  ('AUTBL', 'soccer', 'Austrian Bundesliga', '{"minutes": 90, "ties": true, "data_only": true}'),
  ('SCOPREM', 'soccer', 'Scottish Premiership', '{"minutes": 90, "ties": true, "data_only": true}'),
  ('GRESL', 'soccer', 'Greek Super League', '{"minutes": 90, "ties": true, "data_only": true}'),
  ('ELITESERIEN', 'soccer', 'Eliteserien', '{"minutes": 90, "ties": true, "data_only": true, "calendar_year": true}')
on conflict (league_id) do nothing;
