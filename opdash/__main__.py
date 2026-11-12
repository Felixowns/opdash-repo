import argparse
import os
import threading
import webbrowser
from pathlib import Path


def main():
    ap = argparse.ArgumentParser(prog="opdash", description="Local openpilot drive dashboard")
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (use 0.0.0.0 to open it from your phone on the same network)")
    ap.add_argument("--port", type=int, default=8737)
    ap.add_argument("--data-dir", default=os.environ.get("OPDASH_DATA", "~/.opdash"),
                    help="where drives, parsed logs and videos are kept")
    ap.add_argument("--import", dest="import_dir", metavar="FOLDER",
                    help="copy drives already on this computer into the storage folder, then start")
    ap.add_argument("--open", action="store_true", help="open the dashboard in your browser")
    ap.add_argument("--check", action="store_true", help="only check that everything opdash needs is installed")
    args = ap.parse_args()
    data_dir = Path(os.path.expanduser(args.data_dir))

    from .checks import report, run_checks
    text, can_start = report(run_checks())
    print(text)
    if args.check:
        return
    if not can_start:
        print("\nopdash can't start until the required pieces above are installed.")
        if os.name == "nt":
            input("Press Enter to close...")
        raise SystemExit(1)

    if args.import_dir:
        from .config import Config
        from .routes import Library, import_folder
        lib = Library(Config(data_dir).storage)
        n = import_folder(Path(args.import_dir), lib)
        print(f"imported {n} files from {args.import_dir} into {lib.root}")

    import logging

    class _DropClientResets(logging.Filter):
        """On Windows, asyncio logs a traceback every time the browser drops a connection
        (normal while seeking video). Hide those; keep every other error."""
        def filter(self, record):
            exc = record.exc_info[1] if record.exc_info else None
            return not isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError))

    logging.getLogger("asyncio").addFilter(_DropClientResets())

    import uvicorn
    from .server import create_app

    app = create_app(data_dir)
    url = f"http://{'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host}:{args.port}/"
    print(f"opdash running at {url}  (data: {data_dir})")
    if args.open:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
