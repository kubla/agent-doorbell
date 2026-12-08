import argparse

from . import __version__


def main(argv=None):
    parser = argparse.ArgumentParser(prog="doorbell")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.parse_args(argv)
    parser.print_help()
    return 0
