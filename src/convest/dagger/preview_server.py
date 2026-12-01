"""Loopback-only, range-capable server for an owned historical preview directory."""
import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil


class Handler(SimpleHTTPRequestHandler):
    def log_message(self,*args):pass
    def send_head(self):
        self.selected_range=None
        path=Path(self.translate_path(self.path))
        if self.headers.get('Range') and path.is_file():
            size=path.stat().st_size;match=re.fullmatch(r'bytes=(\d+)-(\d*)',self.headers['Range'])
            if not match:self.send_error(416);return None
            start=int(match[1]);end=min(int(match[2]) if match[2] else size-1,size-1)
            if start>end:self.send_error(416);return None
            self.send_response(206);self.send_header('Content-Type',self.guess_type(str(path)))
            self.send_header('Content-Length',str(end-start+1));self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
            self.send_header('Accept-Ranges','bytes');self.end_headers();self.selected_range=(start,end-start+1);return path.open('rb')
        return super().send_head()
    def copyfile(self,source,output):
        if self.selected_range:
            start,remaining=self.selected_range;source.seek(start)
            try:
                while remaining:
                    data=source.read(min(remaining,1024*1024))
                    if not data:break
                    output.write(data);remaining-=len(data)
            except (BrokenPipeError,ConnectionResetError):pass
        else:
            try:shutil.copyfileobj(source,output)
            except (BrokenPipeError,ConnectionResetError):pass
    def end_headers(self):
        self.send_header('Content-Security-Policy',"default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        self.send_header('X-Content-Type-Options','nosniff');super().end_headers()


def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);p.add_argument('--receipt',type=Path,required=True);a=p.parse_args()
    server=ThreadingHTTPServer(('127.0.0.1',0),partial(Handler,directory=str(a.root.resolve())))
    a.receipt.write_text(json.dumps(dict(pid=os.getpid(),port=server.server_port,root=str(a.root.resolve()))))
    server.serve_forever()


if __name__=='__main__':main()
