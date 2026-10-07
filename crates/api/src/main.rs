//! Thin local API. Durable jobs and receipts use the canonical Python core.
//! No hosted deployment or model/venue-access approval is implied.
use axum::{
    extract::{DefaultBodyLimit, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::Html,
    routing::{get, post},
    Json, Router,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{env, net::SocketAddr, process::Stdio, sync::Arc, time::Duration};
use tokio::{io::AsyncWriteExt, process::Command, sync::Semaphore};

#[derive(Clone)]
struct App {
    python: String,
    db: String,
    token: Option<String>,
    slots: Arc<Semaphore>,
}

type ApiError = (StatusCode, Json<Value>);
fn error(status: StatusCode, code: &str) -> ApiError {
    (status, Json(json!({"error": code})))
}

fn authorize(app: &App, headers: &HeaderMap) -> Result<(), ApiError> {
    if let Some(token) = &app.token {
        let expected = format!("Bearer {token}");
        if headers.get("authorization").and_then(|h| h.to_str().ok()) != Some(&expected) {
            return Err(error(StatusCode::UNAUTHORIZED, "authentication_required"));
        }
    }
    Ok(())
}

async fn bridge(app: &App, command: &str, payload: Value) -> Result<Json<Value>, ApiError> {
    let _permit = app.slots.try_acquire().map_err(|_| error(StatusCode::TOO_MANY_REQUESTS, "busy"))?;
    let result = tokio::time::timeout(Duration::from_secs(15), async {
        let mut child = Command::new(&app.python)
            .args(["-m", "ninety.cli", command, "--db", &app.db])
            .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null())
            .kill_on_drop(true).spawn()?;
        if let Some(mut stdin) = child.stdin.take() {
            stdin.write_all(serde_json::to_vec(&payload)?.as_slice()).await?;
            stdin.shutdown().await?;
        }
        child.wait_with_output().await
    }).await.map_err(|_| error(StatusCode::GATEWAY_TIMEOUT, "worker_timeout"))?
      .map_err(|_| error(StatusCode::SERVICE_UNAVAILABLE, "worker_unavailable"))?;
    if !result.status.success() {
        return Err(error(StatusCode::UNPROCESSABLE_ENTITY, "contract_rejected"));
    }
    if result.stdout.len() > 2_000_000 {
        return Err(error(StatusCode::BAD_GATEWAY, "response_too_large"));
    }
    let value = serde_json::from_slice(&result.stdout)
        .map_err(|_| error(StatusCode::BAD_GATEWAY, "invalid_worker_response"))?;
    Ok(Json(value))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct JobRequest {
    idempotency_key: String,
    packet: Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CollectionRequest {
    idempotency_key: String,
    league: String,
    date: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SlateQuery {
    league: String,
    date: String,
    as_of: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct GameRequest {
    idempotency_key: String,
    collection_id: String,
    event_id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AsOfQuery {
    as_of: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct MarketRequest {
    idempotency_key: String,
    venue: String,
    instrument: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct MarketQuery {
    venue: String,
    instrument: String,
    as_of: Option<String>,
}

async fn coverage(State(app): State<App>, headers: HeaderMap, Query(query): Query<SlateQuery>) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "coverage", json!({"league": query.league, "date": query.date, "as_of": query.as_of})).await
}

async fn game(State(app): State<App>, headers: HeaderMap, Path(id): Path<String>, Query(query): Query<AsOfQuery>) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "game", json!({"event_id": id, "as_of": query.as_of})).await
}

async fn enqueue_game(State(app): State<App>, headers: HeaderMap, Json(request): Json<GameRequest>) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "enqueue-game", json!({"idempotency_key": request.idempotency_key, "collection_id": request.collection_id, "event_id": request.event_id})).await
}

async fn market(State(app): State<App>, headers: HeaderMap, Query(query): Query<MarketQuery>) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "market", json!({"venue": query.venue, "instrument": query.instrument, "as_of": query.as_of})).await
}

async fn enqueue_market(State(app): State<App>, headers: HeaderMap, Json(request): Json<MarketRequest>) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "enqueue-market", json!({"idempotency_key": request.idempotency_key, "venue": request.venue, "instrument": request.instrument})).await
}

async fn providers(State(app): State<App>, headers: HeaderMap) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "providers", json!({})).await
}

async fn slate(State(app): State<App>, headers: HeaderMap, Query(query): Query<SlateQuery>) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "slate", json!({"league": query.league, "date": query.date, "as_of": query.as_of})).await
}

async fn enqueue_collection(State(app): State<App>, headers: HeaderMap, Json(request): Json<CollectionRequest>) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "enqueue-collection", json!({"idempotency_key": request.idempotency_key, "league": request.league, "date": request.date})).await
}

async fn home() -> Html<&'static str> {
    Html(include_str!("../../../web/index.html"))
}
async fn health(State(app): State<App>, headers: HeaderMap) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "health", json!({})).await
}
async fn receipts(State(app): State<App>, headers: HeaderMap) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "receipts", json!({})).await
}
async fn receipt(State(app): State<App>, headers: HeaderMap, Path(id): Path<String>) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "receipt", json!({"receipt_id": id})).await
}
async fn enqueue(State(app): State<App>, headers: HeaderMap, Json(request): Json<JobRequest>) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "enqueue", json!({"idempotency_key": request.idempotency_key, "packet": request.packet})).await
}
async fn job(State(app): State<App>, headers: HeaderMap, Path(id): Path<String>) -> Result<Json<Value>, ApiError> {
    authorize(&app, &headers)?;
    bridge(&app, "job", json!({"job_id": id})).await
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let bind: SocketAddr = env::var("NINETY_BIND").unwrap_or_else(|_| "127.0.0.1:8090".into()).parse()?;
    let token = env::var("NINETY_API_TOKEN").ok().filter(|s| !s.is_empty());
    if token.as_ref().is_some_and(|s| s.len() < 24) {
        return Err("NINETY_API_TOKEN must contain at least 24 characters".into());
    }
    if !bind.ip().is_loopback() && token.is_none() {
        return Err("Non-loopback binding requires authentication. Cloud deployment is not approved yet.".into());
    }
    let app = App {
        python: env::var("NINETY_PYTHON").unwrap_or_else(|_| "python".into()),
        db: env::var("NINETY_DB").unwrap_or_else(|_| "runtime/ninety.sqlite3".into()),
        token,
        slots: Arc::new(Semaphore::new(8)),
    };
    let router = Router::new().route("/", get(home))
        .route("/api/health", get(health)).route("/api/receipts", get(receipts))
        .route("/api/receipts/{id}", get(receipt)).route("/api/jobs", post(enqueue))
        .route("/api/jobs/{id}", get(job))
        .route("/api/providers", get(providers)).route("/api/slate", get(slate))
        .route("/api/collections", post(enqueue_collection))
        .route("/api/coverage", get(coverage)).route("/api/games/{id}", get(game))
        .route("/api/game-collections", post(enqueue_game))
        .route("/api/market", get(market)).route("/api/market-collections", post(enqueue_market))
        .layer(DefaultBodyLimit::max(262_144)).with_state(app);
    let listener = tokio::net::TcpListener::bind(bind).await?;
    eprintln!("NINETY research service listening at {bind}; forecasting models remain fixtures.");
    axum::serve(listener, router).with_graceful_shutdown(async {
        let _ = tokio::signal::ctrl_c().await;
    }).await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_old_extra_request_fields() {
        assert!(serde_json::from_value::<JobRequest>(json!({
            "idempotency_key": "x", "packet": {}, "agent_weights": [1, 2]
        })).is_err());
    }
    #[test]
    fn requires_token_when_configured() {
        let app = App { python: String::new(), db: String::new(), token: Some("test-only-token".into()),
                        slots: Arc::new(Semaphore::new(1)) };
        assert!(authorize(&app, &HeaderMap::new()).is_err());
    }
}
