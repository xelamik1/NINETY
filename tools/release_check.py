"""Reject private files and likely secrets in the Git index without printing values."""
from pathlib import Path
import re
import subprocess

root = Path(__file__).resolve().parents[1]
result = subprocess.run(["git", "ls-files", "--cached", "-z"], cwd=root, capture_output=True, check=True)
paths = [p for p in result.stdout.decode("utf-8").split("\0") if p]
failures = []
patterns = [r"\bsk-[A-Za-z0-9_-]{24,}", r"\bAIza[A-Za-z0-9_-]{30,}",
            r"\bgh[pousr]_[A-Za-z0-9]{30,}", r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
            # Supabase: new-style keys, and legacy JWT keys (three base64 parts, first two start with eyJ)
            r"\bsb_(?:secret|publishable)_[A-Za-z0-9_-]{20,}",
            r"\beyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{20,}"]
private_roots = {"docs", "reports", "archive-private", "runtime", ".tools", "target",
                 "bin", ".codex", ".agents", ".aws", ".venv"}
private_files = {"AGENTS.md", "tools/bootstrap_evidence.py", "tools/reconcile_inventory.py",
                 "tools/verify_audit.py", "prompts/manifest.json"}
public_docs = {"README.md", "engineering/CONFIGURATION.md", "engineering/DATA-API.md",
               "engineering/DEPLOYMENT.md", "engineering/CHANGELOG.md",
               "engineering/SETUP-WINDOWS.md"}
for name in paths:
    path = Path(name)
    lowered = path.name.lower()
    if (path.parts[0].lower() in private_roots or name in private_files
            or any(word in lowered for word in ("handoff", "roadmap", "chat-export"))
            or (path.suffix.lower() == ".md" and name not in public_docs)
            or lowered.startswith((".dev.vars", "secrets"))
            or path.suffix.lower() in {".pem", ".key"}
            or path.suffix.lower() in {".bundle", ".db", ".sqlite", ".sqlite3"}
            or ".sqlite" in lowered or lowered.endswith((".db-wal", ".db-shm"))
            or (lowered.startswith(".env") and path.name != ".env.example")):
        failures.append({"file": name, "reason": "private_path_staged"})
        continue
    content = subprocess.run(["git", "show", ":"+name], cwd=root, capture_output=True,
                             check=True).stdout.decode("utf-8", errors="replace")
    if any(re.search(pattern, content) for pattern in patterns):
        failures.append({"file": name, "reason": "possible_secret"})
if failures:
    for failure in failures:
        print(failure["file"]+": "+failure["reason"])
    raise SystemExit(1)
print(f"Source-control preflight passed for {len(paths)} files. Pattern scanning is not a guarantee.")
