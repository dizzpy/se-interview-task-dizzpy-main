import sys
import os

# allow running this script directly without installing the package
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.db.migrate import run_migrations

if __name__ == "__main__":
    run_migrations()
    print("database ready")
