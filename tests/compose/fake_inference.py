"""Fake OpenAI-compatible server for the Compose network tests (stdlib, `python3 -I`)."""
import http.server
import json
import sys

MODEL = sys.argv[1]


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/v1/models':
            self.reply({'object': 'list', 'data': [{'id': MODEL, 'object': 'model', 'created': 0,
                                                    'owned_by': 'test'}]})
        else:
            self.reply({'error': 'not found'}, 404)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path != '/v1/chat/completions' or request.get('model') != MODEL:
            self.reply({'error': 'unexpected request'}, 400)
            return
        message = {'role': 'assistant', 'content': '<done>gateway round trip</done>'}
        self.reply({'id': 'fake', 'object': 'chat.completion', 'created': 0, 'model': MODEL,
                    'choices': [{'index': 0, 'finish_reason': 'stop', 'message': message}]})

    def reply(self, body, status=200):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


http.server.ThreadingHTTPServer(('0.0.0.0', 1234), Handler).serve_forever()
