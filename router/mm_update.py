"""PUT one Mattermost post through the same ai-crew credential path as `say`.

Called as a subprocess by ``mm.AiCrew.update_post``; it reads the body from stdin
so message text never appears in argv, and answers with the HTTP status plus the
upstream body as JSON.
"""
import json
import sys
from pathlib import Path


def main(argv):
    if len(argv) < 4:
        print(json.dumps({'http': 0, 'error': 'usage: mm_update.py <ai_crew.py> <base> <post_id>'}))
        return 2
    script, base, post_id = argv[1], argv[2], argv[3]
    body = sys.stdin.read()
    sys.path.insert(0, str(Path(script).resolve().parent))
    import ai_crew
    status, payload = ai_crew.mm(base, 'PUT', '/posts/' + str(post_id),
                                 {'id': str(post_id), 'message': body})
    print(json.dumps({'http': status, 'data': payload}, ensure_ascii=False))
    return 0 if status == 200 else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv))
