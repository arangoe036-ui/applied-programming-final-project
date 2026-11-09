"""python -m crux.pipeline data/bramblecote/seed7   (same as: crux ingest data/bramblecote/seed7)"""
import sys

from crux.cli import main

if __name__ == "__main__":
    sys.exit(main(["ingest", *sys.argv[1:]]))
