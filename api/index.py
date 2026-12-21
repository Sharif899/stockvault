import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("STOCKVAULT_DB", "/tmp/stockvault.db")
from stockvault.app import app
