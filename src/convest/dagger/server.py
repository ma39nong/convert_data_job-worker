"""Operator launch point; the ordinary GUI remains available at /."""
import argparse
import json
import threading
import urllib.request
import webbrowser
from convest.gui.server import Server


def main():
    p=argparse.ArgumentParser();p.add_argument('--port',type=int,default=8770);p.add_argument('--no-browser',action='store_true');args=p.parse_args()
    url=f'http://127.0.0.1:{args.port}/dagger'
    try:server=Server(('127.0.0.1',args.port))
    except OSError as error:
        if error.errno!=98:raise
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{args.port}/api/dagger/bootstrap',timeout=3) as r:
                if 'snapshot' not in json.load(r):raise ValueError()
        except Exception:raise SystemExit('端口已被其他程序使用，请另选端口')
        if not args.no_browser:webbrowser.open(url)
        return
    print(url,flush=True)
    if not args.no_browser:threading.Timer(.4,lambda:webbrowser.open(url)).start()
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close()


if __name__=='__main__':main()
