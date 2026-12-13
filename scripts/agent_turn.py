"""CLI entry point for the two-process checkpoint-recovery test."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.agent.runner import main

if __name__ == "__main__":
    sys.exit(main())
