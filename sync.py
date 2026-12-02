#
# Syncs a *top-level* folder on mendeley with a *top-level* folder 
# in remarkable tablet.
#
# Author: Anil Yelam
#
# Prerequisites/Instructions:
# 1. Python3
# 2. pip install mendeley dotenv
# 3. Auth token for mendeley. This requires registering a oauth app 
#    with mendeley and acquiring an auth token, and saving all this 
#    info in .mendeley_config file in current dir or user home.
#    Reference: https://dev.mendeley.com/reference/topics/authorization_auth_code.html
# 4. Download rmapi and setup auth: https://github.com/juruen/rmapi/releases
#    Place the executable in the same folder. A python library would 
#    be more convenient ( https://rmapy.readthedocs.io/en/latest/) but 
#    it doesn't support export feature as of Jan 2021
# 5. Run "python sync.py"
#
# 
# Example workflow:
# When I add papers to folder named "Remarkable" on Mendeley, they 
# automatically appear on my remarkable once I run this script. The 
# same action would also sync any papers and associated annotations 
# already added in remarkable to mendeley i.e., highlights and notes 
# added in remarkable would appear on mendeley (after a mendeley sync).
# Original attachments are preserved. Generated exports are separate attachments.
# Native archives are backed up locally; tablet documents are not auto-deleted.

from pathlib import Path
from pprint import pprint
from render_rmdoc import render_rmdoc, RENDERER_VERSION
import shutil
import logging
import os
import http
import http.server
import webbrowser
import base64
from urllib import parse
import json
import subprocess
import uuid
import tempfile
import zipfile
import hashlib
import re
import sys
import time
from contextlib import contextmanager

BASE = Path(__file__).resolve().parent
os.chdir(BASE)

from mendeley import Mendeley, MendeleyAuthorizationCodeAuthenticator
from mendeley.session import MendeleySession
from mendeley.auth import MendeleyAuthorizationCodeTokenRefresher
from mendeley.exception import MendeleyApiException, MendeleyException
from dotenv import load_dotenv


# Constants
REMARKABLE_FOLDER_IN_MENDELEY = "Remarkable"
MENDELEY_FOLDER_IN_REMARKABLE = "Mendeley"


# Loads env from either of these paths
load_dotenv(Path('~').expanduser()/'.mendeley_config')
load_dotenv(Path()/'.mendeley_config')


mendeley_client = Mendeley(int(os.getenv('MENDELEY_CLIENT_ID')),
                            os.getenv('MENDELEY_CLIENT_SECRET'),
                            redirect_uri=os.getenv('MENDELEY_REDIRECT_URI'))
mendeley_token_b64 = os.getenv('MENDELEY_OAUTH2_TOKEN_BASE64', None)


# Call back server for OAuth
callback_html = '''
<html>
<head>
  <title>Mendeley CLI</title>
</head>
<body>
Login succeeded. You can close this window or tab.<br />
Please follow messages in the terminal to save your token.
</body>
</html>
'''.encode()


class RH(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        query = parse.parse_qs(parse.urlparse(self.path).query)
        auth = mendeley_client.start_authorization_code_flow(query['state'][0])
        mendeley_session = auth.authenticate(f'{mendeley_client.redirect_uri}{self.path}')
        mendeley_token = json.dumps(mendeley_session.token)
        mendeley_token_b64 = base64.b64encode(mendeley_token.encode()).decode()
        self.send_response(http.HTTPStatus.OK)
        self.send_header('Content-type', 'text/html; charset=utf-8')
        self.end_headers()
        self.wfile.write(callback_html)
        print('Login succeeded.')
        print('Please set an environment variable MENDELEY_OAUTH2_TOKEN_BASE64 or add it to a config file:')
        print()
        print(f'MENDELEY_OAUTH2_TOKEN_BASE64={mendeley_token_b64}')
        print()

def get_token():
    """Login and get token"""
    # webbrowser.open(mendeley_client.start_authorization_code_flow().get_login_url())
    print("Open below URL in browser:")
    print(mendeley_client.start_authorization_code_flow().get_login_url())
    netloc = parse.urlparse(mendeley_client.redirect_uri)
    http.server.HTTPServer((netloc.hostname, netloc.port), RH).handle_request()

def get_session():
    if mendeley_token_b64 is None:
        raise MendeleyException('Login required. Please `mendeley get token` first.')
    else:
        mendeley_token = json.loads(base64.b64decode(mendeley_token_b64.encode()).decode())
        auth = MendeleyAuthorizationCodeAuthenticator(mendeley_client, None)
        mendeley_session = MendeleySession(auth.mendeley, token=mendeley_token, client=auth.client,
                                           refresher=MendeleyAuthorizationCodeTokenRefresher(auth))
    return mendeley_session


# Current allowable request range per page: [20, 500]
# Check limit parameter for apis at https://api.mendeley.com/apidocs/docs
MENDELEY_PAGINATION_LIMIT = 500

# Model for mendeley folder
# mendeley library doesn't provide "folders" natively; need to query using raw api
class Folder:
    """Object representing a folder in mendeley"""

    def __init__(self, id, name, parent_id):
        self.id = id
        self.name = name
        self.parent = parent_id

    # Reference: https://api.mendeley.com/apidocs/docs#!/folders/getDocumentsForFolder
    def documents(self, session):
        """Lists all documents in the folder"""
        document_ids = []
        FOLDERS_DOCS_REST_URI = "https://api.mendeley.com/folders/{}/documents?limit={}"
        uri = FOLDERS_DOCS_REST_URI.format(self.id, MENDELEY_PAGINATION_LIMIT)
        rsp = session.request("GET", uri)
        while True:
            # results may be returned in multiple pages
            for f in json.loads(rsp.content):
                document_ids.append(f["id"])
        
            # are there more pages to read?
            if "next" not in rsp.links:
                break
            rsp = session.request("GET", rsp.links["next"]["url"])

        # NOTE: If each get() makes a separate API request, it'll be a lot of requests 
        # if there are a lot of documents in the folder; mendeley may impose api request 
        # quotas but for now, tens of documents seems to be working fine. We may need to
        # move to documents.iter() and get them in big batches if we hit this limit.
        documents = [session.documents.get(id) for id in document_ids]
        return documents

    # Reference: https://api.mendeley.com/apidocs/docs#!/folders/getFolders
    def get_folders(session):
        """Lists <id,name> of all the user folders in mendeley"""
        folders = []
        FOLDERS_REST_URI = "https://api.mendeley.com/folders?limit={}"
        uri = FOLDERS_REST_URI.format(MENDELEY_PAGINATION_LIMIT)
        rsp = session.request("GET", uri)
        while True:
            # results may be returned in multiple pages
            for f in json.loads(rsp.content):
                parent_id = f["parent_id"] if "parent_id" in f else None
                folders.append(Folder(f["id"], f["name"], parent_id))
        
            # are there more pages to read?
            if "next" not in rsp.links:
                break
            rsp = session.request("GET", rsp.links["next"]["url"])
        return folders


# Python wrapper for rmapi
class RmApi:
    def __init__(self, exec_path = "./rmapi.exe"):
        self.path = exec_path

    def _run(self, *args):
        args = (self.path, *args)
        result = subprocess.run(args, capture_output=True)
        if result.returncode != 0:
            raise RuntimeError("RmAPI {} failed: {}".format(args, result.stderr.decode(errors="replace")))
        return result.stdout

    def subfolders(self, parent=None):
        out = self._run("ls") if not parent else self._run("ls", parent)
        # parse entries from rmapi output: this can be very flaky
        entries = out.decode('utf-8').split("\n")
        entries = [e.split("\t") for e in entries]
        return [e[1] for e in entries if e[0] == "[d]"]

    def files(self, parent=None):
        out = self._run("ls") if not parent else self._run("ls", parent)
        # parse entries from rmapi output: this can be very flaky
        entries = out.decode('utf-8').split("\n")
        entries = [e.split("\t") for e in entries]
        return [e[1] for e in entries if e[0] == "[f]"]

    def upload(self, path, folder):
        self._run('put', str(path), folder)

    def ensure(self, path):
        parent = ''
        for name in path.split('/'):
            target = '/'.join(filter(None, [parent, name]))
            if name not in self.subfolders(parent or None):
                self._run('mkdir', target)
            parent = target

    def move(self, old, new):
        self._run('mv', old, new)

    def archive(self, path, tmp):
        result = subprocess.run([str(Path(self.path).resolve()), 'get', path], cwd=tmp, capture_output=True)
        if result.returncode:
            raise RuntimeError(result.stderr.decode(errors='replace'))
        files = list(Path(tmp).glob('*.rmdoc'))
        if len(files) != 1:
            raise RuntimeError('Expected exactly one native archive')
        return files[0]

SETTINGS = BASE / 'sync_settings.json'
STATE = BASE / 'sync_state.json'
ROOT = '3 Resources/Mendeley'

def read_json(path, default):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default

def save_json(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, indent=2), encoding='utf-8')
    os.replace(tmp, path)

@contextmanager
def lock():
    import msvcrt
    with open(BASE / 'sync.lock', 'a+b') as f:
        f.seek(0); f.write(b'0'); f.flush(); f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError('Another synchronization is running')
        try:
            yield
        finally:
            f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)

def safe_name(name, limit=110):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(name)).strip(' .')[:limit].rstrip(' .') or 'Untitled'
    if name.split('.')[0].upper() in {'CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10))}:
        name = '_' + name
    return name

def collection_paths(folders):
    by_id = {f.id:f for f in folders}
    paths = {}
    def visit(fid, trail=()):
        if fid in trail: raise ValueError('Collection hierarchy cycle')
        if fid in paths: return paths[fid]
        f = by_id[fid]
        parent = visit(f.parent, trail+(fid,)) if f.parent in by_id else ''
        name = safe_name(f.name, 65)
        siblings = [x for x in folders if x.parent == f.parent and safe_name(x.name,65).casefold() == name.casefold()]
        if len(siblings)>1: name += ' ['+fid[:8]+']'
        paths[fid] = '/'.join(filter(None,[parent,name]))
        return paths[fid]
    for fid in by_id: visit(fid)
    return paths

def scan(rm, folder):
    result = [folder+'/'+n for n in rm.files(folder)]
    for name in rm.subfolders(folder): result.extend(scan(rm, folder+'/'+name))
    return result

def export_names(docid):
    name = f'{docid}-annotated.pdf'
    return {name,name.replace('-','_')}

def archive_digest(path):
    h = hashlib.sha256()
    with zipfile.ZipFile(path) as z:
        for name in sorted(z.namelist()):
            if name.endswith(('.rm','.pdf','.content')):
                data = z.read(name)
                if name.endswith('.content'):
                    c = json.loads(data)
                    # Ignore reading position; preserve page order and rendering metadata.
                    for key in ('lastOpenedPage','coverPageNumber'): c.pop(key,None)
                    if 'cPages' in c:
                        c['cPages'].pop('lastOpened',None)
                        for p in c['cPages']['pages']:
                            for key in ('scrollTime','verticalScroll','modifed'): p.pop(key,None)
                    data = json.dumps(c,sort_keys=True).encode()
                h.update(name.encode()); h.update(hashlib.sha256(data).digest())
        annotated = any(n.endswith('.rm') for n in z.namelist())
    return h.hexdigest(), annotated

def pdf_bytes(file, folder):
    folder.mkdir(parents=True, exist_ok=True)
    data = Path(file.download(str(folder))).read_bytes()
    if not data.startswith(b'%PDF-'):
        a, b = data.find(b'%PDF-'), data.rfind(b'%%EOF')
        if a < 0 or b < a: raise ValueError('Invalid PDF download')
        data = data[a:b+5]+b'\n'
    import pymupdf
    with pymupdf.open(stream=data, filetype='pdf') as pdf:
        if not len(pdf): raise ValueError('Empty PDF')
    return data


def comparable(data):
    # Ignore only trailing whitespace (SDK multipart extraction may add a newline).
    return data.rstrip(b'\r\n \t')


def preserve_original(file, doc, path, tmp):
    data = pdf_bytes(file, Path(tmp)/('original-'+file.id))
    relative = path.split(ROOT+'/',1)[-1].split('/')
    folder = BASE/'original_pdfs'/Path(*[safe_name(x,65) for x in relative[:-1]])
    folder.mkdir(parents=True,exist_ok=True)
    name = safe_name(doc.title,85)+' ['+doc.id[:8]+']'
    target = folder/(name+'.pdf')
    if target.exists() and target.read_bytes()!=data:
        target = folder/(name+' ['+hashlib.sha256(data).hexdigest()[:16]+'].pdf')
    if not target.exists():
        stage=target.with_suffix('.tmp'); stage.write_bytes(data); os.replace(stage,target)
    if target.read_bytes()!=data: raise RuntimeError('Original backup verification failed')
    print('Original preserved:',target,flush=True)
    return target


def sync_back(rm, path, doc, entry):
    with tempfile.TemporaryDirectory() as tmp:
        archive = rm.archive(path,tmp)
        digest, annotated = archive_digest(archive)
        backup = BASE/'native_backups'/doc.id
        backup.mkdir(parents=True,exist_ok=True)
        dest = backup/(digest+'.rmdoc')
        if not dest.exists():
            stage = dest.with_suffix('.tmp'); shutil.copy2(archive,stage); os.replace(stage,dest)
        files = list(doc.files.iter())
        old = [f for f in files if f.file_name in export_names(doc.id)]
        originals = [f for f in files if f.id not in {x.id for x in old} and f.file_name.lower().endswith('.pdf')]
        if not annotated:
            if old: raise RuntimeError('Native annotations missing; existing exports retained')
            entry['digest']=digest
            return
        if entry.get('digest') == digest and entry.get('export_policy') == 1 and entry.get('renderer_version') == RENDERER_VERSION and len(old)==1 and not originals:
            return
        if len(originals)>1: raise RuntimeError('Multiple source PDFs; manual review required')
        # Preserve the original before changing any remote attachment.
        for f in originals: preserve_original(f,doc,path,tmp)
        out = Path(tmp)/f'{doc.id}_annotated.pdf'.replace('-','_')
        render_rmdoc(archive,out)
        expected = comparable(out.read_bytes())
        # Reuse an existing identical export (also handles retries).
        verified = None
        for f in old:
            if comparable(pdf_bytes(f,Path(tmp)/('verify-'+f.id))) == expected:
                verified=f; break
        if verified is None:
            ids = {f.id for f in files}
            doc.attach_file(str(out))
            candidates=[f for f in doc.files.iter() if f.file_name in export_names(doc.id) and f.id not in ids]
            for f in candidates:
                if comparable(pdf_bytes(f,Path(tmp)/('verify-'+f.id))) == expected:
                    verified=f; break
        if verified is None:
            raise RuntimeError('Uploaded PDF contents not confirmed; previous attachments retained')
        for f in old+originals:
            if f.id != verified.id: f.delete()
        final = list(doc.files.iter())
        if {f.id for f in final if f.file_name.lower().endswith('.pdf')} != {verified.id}:
            raise RuntimeError('Expected exactly one PDF attachment; inspect Mendeley')
        entry['digest']=digest
        entry['export_policy']=1
        entry['renderer_version']=RENDERER_VERSION
        print('Synced (verified single PDF):',path,flush=True)


def upload_original(rm, doc, path):
    with tempfile.TemporaryDirectory() as tmp:
        for f in doc.files.iter():
            if f.file_name in export_names(doc.id) or not f.file_name.lower().endswith('.pdf'): continue
            original=preserve_original(f,doc,path,tmp)
            folder,name=path.rsplit('/',1)
            target=Path(tmp)/'upload'/(name+'.pdf'); target.parent.mkdir(); shutil.copy2(original,target)
            rm.upload(target,folder); return True
    print('No original PDF available; native recovery may be required:',doc.title,flush=True); return False

def main():
    with lock():
        settings = read_json(SETTINGS,{})
        if 'collections' not in settings: raise RuntimeError('Open sync_gui.py and save collection selections first')
        session = get_session(); folders = Folder.get_folders(session); paths = collection_paths(folders)
        selected = set(settings['collections']); rm = RmApi(); state = read_json(STATE,{})
        rm.ensure(ROOT)
        existing = set(scan(rm,ROOT))
        # Adopt legacy UUID-named papers, including the original test folder.
        if 'Mendeley' in rm.subfolders(): existing.update(scan(rm,'Mendeley'))
        docs = {}; memberships = {}
        for f in folders:
            if f.id not in selected: continue
            folder = ROOT+'/'+paths[f.id]; rm.ensure(folder)
            for d in f.documents(session):
                docs[d.id]=d; memberships.setdefault(d.id,[]).append(folder)
        # Retained documents continue syncing annotations even if deselected.
        for did,e in state.items():
            if did not in docs and e.get('path') in existing:
                try: docs[did]=session.documents.get(did)
                except Exception as exc: print('Retained document unavailable:',did,exc,flush=True)
        errors = 0
        for did,d in docs.items():
            try:
                e = state.setdefault(did,{})
                old = e.get('path'); options = memberships.get(did,[])
                legacy = [p for p in existing if p.endswith('---'+did)]
                if not old and len(legacy)==1: old=legacy[0]; e['path']=old; save_json(STATE,state)
                if len(legacy)>1 or (old and any(p!=old for p in legacy)):
                    raise RuntimeError('Multiple legacy copies; resolve manually')
                if old and old not in existing:
                    raise RuntimeError('Tracked tablet document missing; resolve manually to avoid duplicates')
                if old: sync_back(rm,old,d,e); save_json(STATE,state)
                if not options: continue
                folder = old.rsplit('/',1)[0] if old and old.rsplit('/',1)[0] in options else sorted(options,key=lambda p:(-p.count('/'),p.casefold()))[0]
                name = safe_name(d.title); target = folder+'/'+name
                if old and old.rsplit('/',1)[0]==folder and not old.endswith('---'+did): target=old
                occupied = {p.casefold() for p in existing if p!=old}
                if target.casefold() in occupied:
                    if not old and not any(x.get('path','').casefold()==target.casefold() for x in state.values()):
                        raise RuntimeError('Untracked matching tablet title; resolve manually before upload')
                    target=folder+'/'+name+' ['+did[:8]+']'
                if target.casefold() in occupied: raise RuntimeError('Target collision')
                if old and old!=target:
                    # Move to folder first, then rename using full destination path.
                    rm.move(old,target); existing.remove(old); existing.add(target)
                elif not old:
                    if not upload_original(rm,d,target): continue
                    existing.add(target)
                e['path']=target; save_json(STATE,state)
                print('Location:',target,flush=True)
            except Exception as exc:
                errors+=1; print('ERROR:',did,exc,flush=True)
        print(f'Sync finished with {errors} error(s).',flush=True)
        if errors: sys.exit(1)

if __name__=='__main__': main()
