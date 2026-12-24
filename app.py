import os, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
os.chdir(os.path.dirname(os.path.abspath(__file__)))
def run_bot():
    while True:
        with open('paper.log','a') as log:
            p=subprocess.Popen([sys.executable,'-u','paper_bot.py'],stdout=log,stderr=subprocess.STDOUT)
            p.wait()
        time.sleep(10)
threading.Thread(target=run_bot,daemon=True).start()
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path=='/ledger.jsonl':
            data=open('ledger.jsonl','rb').read() if os.path.exists('ledger.jsonl') else b''
            self.send_response(200); self.send_header('Content-Type','application/octet-stream'); self.end_headers(); self.wfile.write(data); return
        lines=open('ledger.jsonl').read().count('\n') if os.path.exists('ledger.jsonl') else 0
        tail=''
        if os.path.exists('paper.log'):
            tail='\n'.join(open('paper.log').read().splitlines()[-20:])
        body=f"paper bot running\nledger lines: {lines}\n\n{tail}".encode()
        self.send_response(200); self.send_header('Content-Type','text/plain; charset=utf-8'); self.end_headers(); self.wfile.write(body)
    def log_message(self,*a): pass
HTTPServer(('0.0.0.0',int(os.environ.get('PORT','7860'))),H).serve_forever()
