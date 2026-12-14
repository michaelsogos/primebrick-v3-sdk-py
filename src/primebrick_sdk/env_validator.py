"""Closed-set microservice boot environment validation — port of sdk env contract."""
import os,re
from pathlib import Path
from urllib.parse import urlparse
ALLOWED_KEYS={"DATABASE_URL"}
SCHEMA_NAME=re.compile(r"^[a-z][a-z0-9_]*$")
RESERVED_PREFIX=re.compile(r"^(DATABASE_|DB_)")

def assert_valid_schema_list(items):
    if len(items)==0: raise Exception("schemas must be a non-empty list (first = the service's primary/owned schema)")
    bad=[x for x in items if not SCHEMA_NAME.match(x)]
    if bad: raise Exception(f"schemas invalid name(s) [{', '.join(bad)}] — must match /^[a-z][a-z0-9_]*$/")
    out=[]
    for x in items:
        if x not in out: out.append(x)
    return out

def _valid_conn_string(url):
    if re.match(r"^postgres(ql)?://",url):
        u=urlparse(url)
        if not u.hostname: raise Exception("no host")
        return
    if re.search(r"\bhost\s*=",url) and re.search(r"\bdbname\s*=",url): return
    raise Exception("DATABASE_URL is neither a postgres:// URL nor a PG keyword conn string (needs host=… dbname=…)")

def assert_db_env(cwd=None):
    errors=[]; cwd=Path(cwd or os.getcwd()); envfile=cwd/".env"
    if envfile.exists():
        for line in envfile.read_text(encoding="utf-8").split("\n"):
            m=re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=",line)
            if m and m.group(1) not in ALLOWED_KEYS: errors.append(f".env contains '{m.group(1)}' — only DATABASE_URL is allowed")
    url=os.environ.get("DATABASE_URL")
    if not url or not url.strip(): errors.append("DATABASE_URL is required and must be non-empty")
    else:
        try: _valid_conn_string(url.strip())
        except Exception as e: errors.append(str(e))
    for key in os.environ:
        if RESERVED_PREFIX.match(key) and key not in ALLOWED_KEYS:
            errors.append(f"env '{key}' is in the reserved DATABASE_*/DB_* namespace but is not an allowed key")
    if errors: raise Exception("DB env contract violated — fix and restart:\n  - "+"\n  - ".join(errors))
    return {"url":url.strip()}

def require_env(schema):
    errors=[]; env={}
    for key,spec in schema.items():
        value=os.environ.get(key,spec.get("default"))
        env[key]=value
        if spec.get("required") and (value is None or value==""):
            errors.append(f"{key} is required"+(f" ({spec['description']})" if spec.get("description") else ""))
    if errors: raise Exception("Environment validation failed:\n  - "+"\n  - ".join(errors))
    return env
