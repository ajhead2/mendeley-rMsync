import tkinter as tk
from tkinter import ttk, messagebox
import subprocess, sys, threading, queue
from sync import BASE, SETTINGS, read_json, save_json, get_session, Folder, collection_paths

root = tk.Tk(); root.title('Mendeley – reMarkable Sync'); root.geometry('760x680')
settings = read_json(SETTINGS, {'collections':[], 'interval':30})
selected = set(settings['collections']); variables = {}; events = queue.Queue(); running = False
frame = ttk.Frame(root,padding=12); frame.pack(fill='both',expand=True)
ttk.Label(frame,text='Collections to synchronize — 3 Resources/Mendeley').pack(anchor='w')
canvas = tk.Canvas(frame,height=300); scroll = ttk.Scrollbar(frame,orient='vertical',command=canvas.yview)
scroll.pack(side='right',fill='y'); canvas.pack(fill='both',expand=True); canvas.configure(yscrollcommand=scroll.set)
inner = ttk.Frame(canvas); canvas.create_window((0,0),window=inner,anchor='nw'); inner.bind('<Configure>',lambda e:canvas.configure(scrollregion=canvas.bbox('all')))
bar = ttk.Frame(frame); bar.pack(fill='x',pady=6)
interval = tk.StringVar(value=str(settings.get('interval',30)))
ttk.Label(bar,text='Automatic interval (minutes):').pack(side='left'); ttk.Entry(bar,textvariable=interval,width=5).pack(side='left')
log = tk.Text(frame,height=12,wrap='word'); log.pack(fill='both',expand=True)
def say(s): log.insert('end',s+'\n'); log.see('end')
def save():
    try:
        minutes=int(interval.get()); assert 1<=minutes<=1440
        if not variables: raise ValueError('Collections not loaded')
        save_json(SETTINGS,{'collections':[k for k,v in variables.items() if v.get()], 'interval':minutes})
        say('Settings saved. Deselected papers remain on tablet and continue annotation sync.'); return True
    except Exception as e: messagebox.showerror('Settings',str(e)); return False

def worker(args):
    try:
        with subprocess.Popen(args,cwd=BASE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace') as p:
            for line in p.stdout: events.put(('log',line.rstrip()))
            events.put(('log',f'Exit code: {p.wait()}'))
    except Exception as e: events.put(('log',str(e)))
    finally: events.put(('done',None))
def start(args):
    global running
    if running: return
    running=True; threading.Thread(target=worker,args=(args,),daemon=True).start()
def sync_now():
    if save(): start([sys.executable,'-u',str(BASE/'sync.py')])
def schedule():
    if not save(): return
    # Use a batch launcher so Task Scheduler has an explicit working directory.
    launcher=BASE/'periodic_sync.cmd'
    launcher.write_text(f'@echo off\ncd /d "{BASE}"\n"{sys.executable}" -u "{BASE / "sync.py"}" >> "{BASE / "sync.log"}" 2>&1\n',encoding='utf-8')
    start(['schtasks','/Create','/TN','Mendeley reMarkable Sync','/SC','MINUTE','/MO',interval.get(),'/TR',f'cmd.exe /c "{launcher}"','/IT','/F'])
buttons=ttk.Frame(frame); buttons.pack(fill='x',pady=5)
for label,cmd in [('Select all',lambda:[v.set(True) for v in variables.values()]),('Clear',lambda:[v.set(False) for v in variables.values()]),('Save',save),('Sync now',sync_now),('Enable/update schedule',schedule),('Disable schedule',lambda:start(['schtasks','/Delete','/TN','Mendeley reMarkable Sync','/F']))]: ttk.Button(buttons,text=label,command=cmd).pack(side='left',padx=2)
def load():
    try:
        folders=Folder.get_folders(get_session()); paths=collection_paths(folders); events.put(('folders',paths))
    except Exception as e: events.put(('log',f'Collection loading failed: {e}'))
def poll():
    global running
    while not events.empty():
        kind,data=events.get()
        if kind=='log': say(data)
        elif kind=='done': running=False
        elif kind=='folders':
            for fid,path in sorted(data.items(),key=lambda x:x[1].casefold()):
                v=tk.BooleanVar(value=fid in selected); variables[fid]=v
                ttk.Checkbutton(inner,text=path.split('/')[-1],variable=v).pack(anchor='w',padx=16*path.count('/'))
            say('Collections loaded. Select each desired collection explicitly.')
    root.after(150,poll)
threading.Thread(target=load,daemon=True).start(); poll(); root.mainloop()
