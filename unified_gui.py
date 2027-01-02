"""Shared sports launcher; loading schedules does not spend provider credits."""
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from datetime import date, datetime
from pathlib import Path
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText
import webbrowser
from zoneinfo import ZoneInfo
from unified_plan import MAX_GAMES, estimate_cost, pregame_event

ROOT = Path(__file__).resolve().parent
ET = ZoneInfo("America/New_York")
SETUP = {
    "openai": ("OpenAI (paid)", "OPENAI_API_KEY","openai_api_key","https://platform.openai.com/api-keys"),
    "gemini": ("Gemini", "GEMINI_API_KEY","gemini_api_key","https://aistudio.google.com/apikey"),
    "groq": ("Groq", "GROQ_API_KEY","groq_api_key","https://console.groq.com/keys"),
    "nvidia": ("NVIDIA NIM", "NVIDIA_API_KEY","nvidia_api_key","https://build.nvidia.com/"),
    "openrouter": ("OpenRouter", "OPENROUTER_API_KEY","openrouter_api_key","https://openrouter.ai/settings/keys"),
    "odds": ("The Odds API", "THE_ODDS_API_KEY","the_odds_api_key","https://the-odds-api.com/"),
}


def build_commands(groups,*,paid,ai,odds,week="",day="",nhl_day="",top25=True):
    """Route only NHL to its isolated engine; preserve football arguments."""
    cmds=[]
    for sport,ids in groups.items():
        if sport=="nhl":
            cmd=[sys.executable,str(ROOT/"nhl_runner.py"),"--sport","nhl","--event-ids",",".join(ids)]
            if nhl_day:cmd+=["--date",nhl_day]
            if paid:cmd+=["--paid"]
            if not ai:cmd+=["--no-ai"]
            cmd+=["--odds-api" if odds else "--no-odds-api"]
        else:
            cmd=[sys.executable,str(ROOT/("paid_runner.py" if paid else "main.py")),"--sport",sport,"--event-ids",",".join(ids)]
            if not paid:cmd+=["--no-gui"]
            if sport=="nfl" and week:cmd+=["--week",week]
            if sport=="college":
                if day:cmd+=["--date",day]
                if not top25:cmd+=["--all-college-games"]
            if paid:
                if odds:cmd+=["--odds-api"]
            else:
                if not odds:cmd+=["--no-odds-api"]
                if not ai:cmd+=["--no-ai"]
        cmds.append(cmd)
    return cmds

class Wizard:
    def __init__(self,root):
        self.root=root
        root.title("Sports Research — Slate Builder")
        root.geometry("920x720");root.minsize(810,590)
        style=ttk.Style(root)
        style.configure("Heading.TLabel",font=("TkDefaultFont",18,"bold"))
        style.configure("Estimate.TLabel",font=("TkDefaultFont",14,"bold"))
        self.mode=tk.StringVar(value="free");self.ai=tk.BooleanVar(value=True);self.odds=tk.BooleanVar(value=False)
        self.sports={"nfl":tk.BooleanVar(value=True),"college":tk.BooleanVar(value=False),"nhl":tk.BooleanVar(value=False)}
        self.week=tk.StringVar();self.day=tk.StringVar(value=datetime.now(ET).date().isoformat());self.nhl_day=tk.StringVar(value=datetime.now(ET).date().isoformat())
        self.top25=tk.BooleanVar(value=True);self.allowance=tk.StringVar(value="1.50")
        self.rates=[tk.StringVar() for _ in range(3)]
        self.events=[];self.checks=[];self.keys={};self.msg=queue.Queue();self.running=False
        self.frame=ttk.Frame(root,padding=24);self.frame.pack(fill="both",expand=True)
        self.screen1()
    def clear(self,title,subtitle):
        for w in self.frame.winfo_children():w.destroy()
        self.top=ttk.Frame(self.frame);self.top.pack(fill="x",pady=(0,12))
        ttk.Label(self.top,text=title,style="Heading.TLabel").pack(side="left")
        self.cost=ttk.Label(self.top,style="Estimate.TLabel");self.cost.pack(side="right")
        ttk.Label(self.frame,text=subtitle,wraplength=800).pack(anchor="w",pady=(0,15))
    def nav(self,back,next_,label="Continue"):
        f=ttk.Frame(self.frame);f.pack(side="bottom",fill="x",pady=(12,0))
        if back:ttk.Button(f,text="Back",command=back).pack(side="left")
        if next_:ttk.Button(f,text=label,command=next_).pack(side="right")
    def screen1(self):
        self.clear("Choose analysis mode","Choose an engine. Selecting a mode does not make any API requests.")
        ttk.Radiobutton(self.frame,text="Free / research engine",variable=self.mode,value="free").pack(anchor="w",pady=8)
        ttk.Label(self.frame,text="Independent research, optional free-provider AI, and optional sportsbook lines.",wraplength=780).pack(anchor="w",padx=24)
        ttk.Radiobutton(self.frame,text="Paid / Gold Standard engine",variable=self.mode,value="paid").pack(anchor="w",pady=(24,8))
        ttk.Label(self.frame,text="OpenAI web-assisted analysis, full-depth NFL sections, college-tailored analysis, and experimental NHL analysis. API billing is separate from ChatGPT Plus.",wraplength=780).pack(anchor="w",padx=24)
        self.nav(None,self.screen2)
    def existing(self,name):
        import keyring
        _,env,account,_=SETUP[name]
        if os.environ.get(env,"").strip():return True
        try:return bool(keyring.get_password("Betting Spreads",account))
        except Exception:return False
    def screen2(self):
        self.clear("API setup","Keys stay in environment variables or the system keychain. Blank fields keep existing credentials.")
        ttk.Checkbutton(self.frame,text="Use AI analysis",variable=self.ai).pack(anchor="w")
        ttk.Checkbutton(self.frame,text="Use The Odds API (live lines; may spend quota)",variable=self.odds).pack(anchor="w",pady=(4,12))
        ttk.Label(self.frame,text="Disable Odds API for independent research and saved historical lines. With AI disabled the deterministic research-only engine is used (no Odds API).",wraplength=800).pack(anchor="w",pady=(0,12))
        names=["openai"] if self.mode.get()=="paid" else ["groq","gemini","nvidia","openrouter"]
        grid=ttk.Frame(self.frame);grid.pack(fill="x");grid.columnconfigure(1,weight=1);self.keys={}
        for i,name in enumerate(names+["odds"]):
            label,env,account,url=SETUP[name]
            ttk.Label(grid,text=label).grid(row=i,column=0,sticky="w",pady=6,padx=(0,10))
            self.keys[name]=ttk.Entry(grid,show="•");self.keys[name].grid(row=i,column=1,sticky="ew",pady=6)
            ttk.Label(grid,text="Configured" if self.existing(name) else "Not configured").grid(row=i,column=2,padx=8)
            ttk.Button(grid,text="Get key",command=lambda u=url:webbrowser.open(u)).grid(row=i,column=3)
        ttk.Label(self.frame,text="Open the provider's key page, sign in, create a key and paste it here. For OpenAI add API billing first. Free tiers have usage limits; use free models/keys. For sportsbook lines, check your Odds API quota before enabling.",wraplength=800).pack(anchor="w",pady=12)
        self.nav(self.screen1,self.save_setup)
    def save_setup(self):
        import keyring
        if not self.ai.get() and self.odds.get():
            messagebox.showerror("Mode","The existing no-AI engine requires Odds API disabled.");return
        try:
            for name,entry in self.keys.items():
                k=entry.get().strip()
                if k:keyring.set_password("Betting Spreads",SETUP[name][2],k)
        except Exception:
            messagebox.showerror("Keychain","Could not save keys; set provider environment variables in Terminal instead.");return
        if self.ai.get() and self.mode.get()=="paid" and not self.existing("openai"):
            messagebox.showerror("API setup","Configure an OpenAI API key or disable AI.");return
        if self.ai.get() and self.mode.get()=="free" and not any(self.existing(n) for n in ("groq","gemini","nvidia","openrouter")):
            messagebox.showerror("API setup","Configure at least one free-provider key or disable AI.");return
        if self.odds.get() and not self.existing("odds"):
            messagebox.showerror("API setup","Configure The Odds API key or disable live odds.");return
        self.screen3()
    def screen3(self):
        self.clear("Choose sports","NFL, college football, and experimental NHL share the launcher. Hockey has separate workbooks and history. Select up to 16 games total.")
        for key,name in (("nfl","NFL"),("college","College football"),("nhl","NHL hockey — experimental")):
            ttk.Checkbutton(self.frame,text=name,variable=self.sports[key]).pack(anchor="w",pady=7)
        for name in ("NBA — planned","College basketball — planned"):
            ttk.Checkbutton(self.frame,text=name,state="disabled").pack(anchor="w",pady=4)
        ttk.Label(self.frame,text="NFL week (blank = current scoreboard)").pack(anchor="w",pady=(18,2));ttk.Entry(self.frame,textvariable=self.week,width=12).pack(anchor="w")
        ttk.Label(self.frame,text="College date (ET, YYYY-MM-DD; blank = next 7 days)").pack(anchor="w",pady=(12,2));ttk.Entry(self.frame,textvariable=self.day,width=18).pack(anchor="w")
        ttk.Checkbutton(self.frame,text="Top 25 Rankings Only",variable=self.top25).pack(anchor="w",pady=5)
        ttk.Label(self.frame,text="NHL date (ET, YYYY-MM-DD)").pack(anchor="w",pady=(12,2));ttk.Entry(self.frame,textvariable=self.nhl_day,width=18).pack(anchor="w")
        self.nav(self.screen2,self.load_games,"Load games")
    def load_games(self):
        if not any(x.get() for x in self.sports.values()):messagebox.showerror("Sports","Choose at least one sport.");return
        try:
            week=int(self.week.get()) if self.week.get() else None
            if week is not None and not 1<=week<=18:raise ValueError
            day=date.fromisoformat(self.day.get()) if self.day.get() else None
            nhl_day=date.fromisoformat(self.nhl_day.get()) if self.sports["nhl"].get() else None
        except ValueError:
            messagebox.showerror("Date or week","Enter week 1–18 and date YYYY-MM-DD, or leave blank.");return
        selected=[k for k,v in self.sports.items() if v.get()];top25=self.top25.get()
        self.clear("Loading games","Fetching public ESPN and NHL schedules only. No AI or Odds API requests.")
        def work():
            from main import fetch_scoreboard,extract_games,game_is_no_longer_pregame
            from college_football import fetch_college_games
            groups=[];errors=[]
            for sport in selected:
                try:
                    if sport=="nhl":
                        from nhl_research import fetch_nhl_games,is_pregame
                        games,season,label=fetch_nhl_games(nhl_day)
                        groups.extend((sport,g) for g in games if is_pregame(g))
                    else:
                        games,season,label=extract_games(fetch_scoreboard(week)) if sport=="nfl" else fetch_college_games(day, top25_only=top25)
                        groups.extend((sport,g) for g in games if g.get("event_id") and not game_is_no_longer_pregame(g) and pregame_event(g))
                except Exception as exc:errors.append(f"{sport}: {exc}")
            self.msg.put(("games",(groups,errors)))
        threading.Thread(target=work,daemon=True).start();self.root.after(100,self.poll)
    def poll(self):
        try:kind,data=self.msg.get_nowait()
        except queue.Empty:self.root.after(100,self.poll);return
        if kind=="games":
            self.events,errors=data;self.screen4(errors);return
        if kind=="line":self.log.insert("end",data);self.log.see("end")
        elif kind=="done":
            self.running=False;self.log.insert("end",data+"\n");self.log.see("end")
            ttk.Button(self.frame,text="Back to game selection",command=self.screen4).pack(anchor="w",pady=8);return
        self.root.after(10,self.poll)
    def screen4(self,errors=()):
        self.clear("Select matchups","Only pregame events; limit 16 overall. Estimate covers paid AI only, not sportsbook credits or taxes.")
        if errors:ttk.Label(self.frame,text=" | ".join(errors),wraplength=800).pack(anchor="w")
        if self.mode.get()=="paid" and self.ai.get():
            f=ttk.Frame(self.frame);f.pack(fill="x")
            ttk.Label(f,text="Planning USD per game (editable):").pack(side="left")
            e=ttk.Entry(f,textvariable=self.allowance,width=9);e.pack(side="left",padx=6);e.bind("<KeyRelease>",lambda _:self.update_cost())
            ttk.Label(f,text="Default based on earlier run: approx. $3 / 2 games.").pack(side="left")
            r=ttk.Frame(self.frame);r.pack(fill="x",pady=5)
            for label,var in zip(("Input $/M","Output $/M","Web calls $/1k"),self.rates):
                ttk.Label(r,text=label).pack(side="left",padx=(6,2))
                e=ttk.Entry(r,textvariable=var,width=7);e.pack(side="left");e.bind("<KeyRelease>",lambda _:self.update_cost())
            ttk.Button(r,text="Pricing",command=lambda:webbrowser.open("https://openai.com/api/pricing/")).pack(side="left",padx=8)
            ttk.Label(self.frame,text="Optional: enter all three current rates for a median of your recent paid requests; otherwise use the planning allowance.",wraplength=800).pack(anchor="w")
        btns=ttk.Frame(self.frame);btns.pack(fill="x",pady=8)
        ttk.Button(btns,text="Select first 16",command=lambda:self.set_all(True)).pack(side="left")
        ttk.Button(btns,text="Clear",command=lambda:self.set_all(False)).pack(side="left",padx=6)
        self.count=ttk.Label(btns);self.count.pack(side="right")
        box=ttk.Frame(self.frame);box.pack(fill="both",expand=True)
        canvas=tk.Canvas(box,highlightthickness=0);scroll=ttk.Scrollbar(box,orient="vertical",command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set);scroll.pack(side="right",fill="y");canvas.pack(side="left",fill="both",expand=True)
        content=ttk.Frame(canvas);win=canvas.create_window((0,0),window=content,anchor="nw")
        content.bind("<Configure>",lambda _:canvas.configure(scrollregion=canvas.bbox("all")));canvas.bind("<Configure>",lambda e:canvas.itemconfigure(win,width=e.width))
        self.checks=[]
        for sport,g in self.events:
            b=tk.BooleanVar(value=False);self.checks.append(b)
            name={"nfl":"NFL","college":"CFB","nhl":"NHL"}[sport]
            ttk.Checkbutton(content,text=f"{name} | {g['Away Team']} at {g['Home Team']} — {g['Game Date (ET)']}",variable=b,command=self.update_cost).pack(anchor="w",pady=6)
        self.nav(self.screen3,self.start,"Run selected games");self.update_cost()
    def set_all(self,value):
        for i,b in enumerate(self.checks):b.set(value and i<MAX_GAMES)
        self.update_cost()
    def get_estimate(self,n):
        rates=tuple(v.get().strip() for v in self.rates)
        return estimate_cost(n,self.allowance.get(),paid=self.mode.get()=="paid",ai=self.ai.get(),
                             rates=rates if all(rates) else None,
                             ledger=Path.home()/".betting_spreads"/"api_usage.jsonl",
                             model=os.environ.get("BETTING_OPENAI_MODEL","gpt-6-astra"))
    def update_cost(self):
        n=sum(b.get() for b in self.checks);self.count.configure(text=f"{n} / {MAX_GAMES} selected")
        try:
            price,_=self.get_estimate(n)
            self.cost.configure(text=f"Est. USD {price:.2f} AI" if self.mode.get()=="paid" and self.ai.get() else "No paid AI planned")
        except ValueError:self.cost.configure(text="Check count / allowance")
    def start(self):
        groups={}
        for (sport,g),b in zip(self.events,self.checks):
            if b.get():groups.setdefault(sport,[]).append(str(g["event_id"]))
        n=sum(map(len,groups.values()))
        if not 1<=n<=MAX_GAMES:messagebox.showerror("Selection","Select 1–16 games.");return
        paid=self.mode.get()=="paid" and self.ai.get()
        try:cost,basis=self.get_estimate(n)
        except ValueError:messagebox.showerror("Estimate","Enter a valid allowance.");return
        if not messagebox.askyesno("Run analysis",f"Run {n} game(s)?\nPaid AI estimate: USD {cost:.2f} (not a cap). {basis}.\nOdds API: {'enabled; quota may be used' if self.odds.get() else 'disabled'}."):return
        cmds=build_commands(groups,paid=paid,ai=self.ai.get(),odds=self.odds.get(),week=self.week.get(),
                            day=self.day.get(),nhl_day=self.nhl_day.get(),top25=self.top25.get())
        self.clear("Running selected slate","Each sport produces its own workbook. Keep this window open; provider usage appears below.")
        self.log=ScrolledText(self.frame,height=25,wrap="word");self.log.pack(fill="both",expand=True);self.running=True
        def run():
            failures=[];env={**os.environ,"AI_ALLOW_PAID":"0","PYTHONUNBUFFERED":"1"}
            try:
                for cmd in cmds:
                    with subprocess.Popen(cmd,cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True) as p:
                        for line in p.stdout:self.msg.put(("line",line))
                        if p.wait():failures.append(cmd[cmd.index("--sport")+1])
            except Exception as exc:failures.append(str(exc))
            self.msg.put(("done","Finished. Check analysis counts and saved workbook paths above." if not failures else "Some runs failed: "+", ".join(failures)))
        threading.Thread(target=run,daemon=True).start();self.root.after(50,self.poll)
    def close(self):
        if self.running:messagebox.showinfo("Analysis running","Wait for the active run to finish.");return
        self.root.destroy()

def launch():
    root=tk.Tk();app=Wizard(root);root.protocol("WM_DELETE_WINDOW",app.close);root.mainloop()

if __name__=="__main__":launch()
