import os
import secrets
from pathlib import Path

if not Path(".env").exists():
    with open(".env", "x") as f:
        for key in "POSTGRES_PASSWORD INTERNAL ADMIN ALICE ANTON OLGA BORIS".split():
            print(key, os.getenv(key) or secrets.token_hex(24), sep="=", file=f)
Path("results").mkdir(exist_ok=True)
