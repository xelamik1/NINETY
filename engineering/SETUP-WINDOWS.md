# Setting up NINETY on your Windows PC (about 10 minutes)

This connects your PC to the NINETY brain in Supabase. You only do it once.
Your keys stay on your PC, in a private file outside the code folder. They never go to GitHub.

## 1. Get the latest code

Open **PowerShell** (Start menu → type `PowerShell`) and run:

```powershell
cd "$env:USERPROFILE\OneDrive\Desktop\NINETY v1"
git pull origin main
```

You should see files like `ninety/store/` and `tools/setup-secrets.ps1` arrive.
If `git` says your files have local changes, stop and ask Claude before doing anything else.

## 2. Check Python

```powershell
python --version
```

You need **Python 3.11 or newer**. If the command isn't found, install Python from python.org
(tick **"Add python.exe to PATH"** during install), then open a new PowerShell window.

## 3. Copy your Supabase secret key

1. Go to [supabase.com/dashboard](https://supabase.com/dashboard) → project **ninety-sports**.
2. Open **Project Settings → API Keys**.
3. Under **Secret keys**, copy the key that starts with `sb_secret_` (create one if none exists; name it `ninety-pc`).

Do **not** use the "publishable" key, and never paste the secret key into a chat, a website, or a file inside the NINETY folder.

## 4. Save your keys privately

In the same PowerShell window (still inside the NINETY v1 folder):

```powershell
powershell -ExecutionPolicy Bypass -File .\tools\setup-secrets.ps1
```

- **Project URL:** just press Enter (it's already filled in).
- **Supabase SECRET key:** paste it and press Enter. The typing is hidden, so you won't see anything appear.
- **Other keys** (DeepSeek, etc.): paste them if you have them handy, or press Enter to skip. You can re-run the script any time to add them.

The script saves everything to `C:\Users\<you>\.ninety\secrets.json`, locks that file to your Windows account, and tells NINETY where to find it.

## 5. Test the connection

**Close PowerShell and open a new window** (so it picks up the new settings), then:

```powershell
cd "$env:USERPROFILE\OneDrive\Desktop\NINETY v1"
python -m ninety store-check
```

You should see something like:

```
OK: supabase store reachable; 6 leagues present; run run:store-check:...
```

Then `python -m ninety runs` shows that check in the brain's run log.

## If something goes wrong

| Message | What it means | Fix |
|---|---|---|
| `FAILED: SUPABASE_SECRET_KEY is required...` | The new settings aren't loaded | Open a **new** PowerShell window; re-run step 4 if it persists |
| `failed (401)` or `Invalid API key` | Wrong key | Re-run step 4 with the `sb_secret_` key (not the publishable one) |
| `network failure reaching Supabase` | No internet or firewall/VPN blocking | Check your connection; try again off school Wi-Fi |
| `private secret configuration invalid` | The secrets file is damaged | Delete `C:\Users\<you>\.ninety\secrets.json` and re-run step 4 |
| `No module named ninety` | You're not in the NINETY folder | `cd` into `NINETY v1` first (step 1) |

## Switching back to the offline test copy

To use the local test database instead of Supabase for one window only:

```powershell
$env:NINETY_STORE = "local"
```

## What's stored where

| Thing | Location | In GitHub? |
|---|---|---|
| Code | `Desktop\NINETY v1` | Yes (private repo) |
| Your keys | `C:\Users\<you>\.ninety\secrets.json` | **Never** |
| The brain (games, forecasts, reviews, lessons) | Supabase project `ninety-sports` | No |
| Offline test database | `NINETY v1\runtime\brain.sqlite3` | No |
