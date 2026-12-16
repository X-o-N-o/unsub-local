import argparse
import webbrowser

from .server import App


def main():
    parser = argparse.ArgumentParser(
        prog="unsub-local",
        description="Scan your mailbox for newsletters and unsubscribe locally.")
    parser.add_argument("--port", type=int, default=0,
                        help="local port (default: a random free port)")
    parser.add_argument("--no-browser", action="store_true",
                        help="do not open the browser automatically")
    args = parser.parse_args()

    app = App(args.port)
    print(f"unsub-local is running at {app.url}")
    print("Press Ctrl+C or use 'Log out & quit' in the browser to stop.")
    if not args.no_browser:
        webbrowser.open(app.url)
    try:
        app.serve()
    except KeyboardInterrupt:
        pass
    print("Logged out. No credentials were stored.")


if __name__ == "__main__":
    main()
