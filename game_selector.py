"""Native Tkinter selector for Sunday and non-Sunday NFL slates."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def select_games_gui(games: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Choose Sunday or non-Sunday games, then select individual matchups."""
    try:
        import tkinter as tk
        from tkinter import messagebox
    except Exception as exc:
        raise RuntimeError(
            "The matchup-selection window requires Tkinter. Use --no-gui to analyze the full scoreboard."
        ) from exc

    root = tk.Tk()
    college = bool(games and games[0].get("sport") == "college")
    root.title("Betting Spreads — Choose College Games" if college else "Betting Spreads — Choose NFL Games")
    root.geometry("590x650")
    root.minsize(500, 450)
    root.attributes("-topmost", True)
    mode = tk.StringVar(value="all" if college else "sunday")
    selected_vars: list[tuple[dict[str, Any], Any]] = []

    tk.Label(root, text="Choose the slate", font=("Arial", 15, "bold")).pack(
        anchor="w", padx=18, pady=(16, 8)
    )
    radio_row = tk.Frame(root)
    radio_row.pack(fill="x", padx=18)
    tk.Radiobutton(
        radio_row, text="Sunday slate", variable=mode, value="sunday",
        command=lambda: refresh_games()
    ).pack(side="left", padx=(0, 18))
    tk.Radiobutton(
        radio_row, text="Non-Sunday (Thu / Fri / Sat / Mon)", variable=mode,
        value="other", command=lambda: refresh_games()
    ).pack(side="left")
    tk.Radiobutton(
        root, text="Entire week (all game days)", variable=mode,
        value="all", command=lambda: refresh_games()
    ).pack(anchor="w", padx=18, pady=(6, 0))

    tk.Label(
        root,
        text="All games start selected. Uncheck any matchups you do not want analyzed.",
        wraplength=540, justify="left",
    ).pack(anchor="w", padx=18, pady=(10, 8))

    controls = tk.Frame(root)
    controls.pack(fill="x", padx=18, pady=(0, 8))
    count_label = tk.Label(controls, text="")
    count_label.pack(side="left")
    list_container = tk.Frame(root, bd=1, relief="solid")
    list_container.pack(fill="both", expand=True, padx=18, pady=4)
    canvas = tk.Canvas(list_container, highlightthickness=0)
    scrollbar = tk.Scrollbar(list_container, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=scrollbar.set)
    scrollbar.pack(side="right", fill="y")
    canvas.pack(side="left", fill="both", expand=True)
    list_frame = tk.Frame(canvas)
    canvas_window = canvas.create_window((0, 0), window=list_frame, anchor="nw")
    list_frame.bind(
        "<Configure>",
        lambda _event: canvas.configure(scrollregion=canvas.bbox("all"))
    )
    canvas.bind(
        "<Configure>",
        lambda event: canvas.itemconfigure(canvas_window, width=event.width)
    )

    def refresh_games() -> None:
        nonlocal selected_vars
        for child in list_frame.winfo_children():
            child.destroy()
        selected_vars = []
        subset = []
        for game in games:
            try:
                kickoff = datetime.fromisoformat(
                    str(game.get("event_start_utc", "")).replace("Z", "+00:00")
                ).astimezone(ET)
                is_sunday = kickoff.weekday() == 6
            except ValueError:
                is_sunday = True
            if mode.get() == "all" or (mode.get() == "sunday" and is_sunday) or (mode.get() == "other" and not is_sunday):
                subset.append(game)
        if not subset:
            tk.Label(list_frame, text="No games found in this slate.").pack(
                anchor="w", padx=12, pady=12
            )
        for game in subset:
            label = (
                f"{game.get('Away Team')} at {game.get('Home Team')}\n"
                f"{game.get('Game Date (ET)', '')}" + (f" | ranks {game.get('away_rank') or 'NR'} / {game.get('home_rank') or 'NR'} | {game.get('bowl') or ''}" if college else "")
            )
            value = tk.BooleanVar(value=True)
            tk.Checkbutton(
                list_frame, text=label, variable=value, anchor="w",
                justify="left", wraplength=500,
            ).pack(fill="x", anchor="w", padx=8, pady=4)
            selected_vars.append((game, value))
        count_label.config(text=f"{len(subset)} games in this slate")

    def set_all(value: bool) -> None:
        for _, variable in selected_vars:
            variable.set(value)

    tk.Button(controls, text="Select all", command=lambda: set_all(True)).pack(side="right", padx=4)
    tk.Button(controls, text="Select none", command=lambda: set_all(False)).pack(side="right", padx=4)

    result: dict[str, list[dict[str, Any]]] = {"games": []}

    def submit() -> None:
        chosen = [game for game, variable in selected_vars if variable.get()]
        if not chosen:
            messagebox.showwarning(
                "No games selected", "Select at least one matchup to continue.", parent=root
            )
            return
        result["games"] = chosen
        root.destroy()

    tk.Button(
        root, text="Analyze selected games", command=submit,
        font=("Arial", 11, "bold"), padx=16, pady=8,
    ).pack(pady=14)
    refresh_games()
    root.mainloop()
    if not result["games"]:
        raise RuntimeError("Game selection was cancelled.")
    return result["games"]



def select_sport_gui():
    """Choose sport and API mode before fetching either scoreboard."""
    import tkinter as tk
    from tkinter import messagebox
    from datetime import date
    root = tk.Tk()
    root.title("Betting Spreads — Sport and research mode")
    root.geometry("480x330")
    sport = tk.StringVar(value="nfl")
    day = tk.StringVar(value="")
    cfp = tk.BooleanVar(value=False)
    odds = tk.BooleanVar(value=False)
    ai = tk.BooleanVar(value=True)
    result = []
    tk.Label(root, text="Choose football league", font=("Arial", 15, "bold")).pack(pady=10)
    tk.Radiobutton(root, text="NFL", value="nfl", variable=sport).pack(anchor="w", padx=20)
    tk.Radiobutton(root, text="College football — Top 25 (maximum 16 games)", value="college", variable=sport).pack(anchor="w", padx=20)
    tk.Label(root, text="College slate date (YYYY-MM-DD; blank = next 7 days)").pack(pady=(12, 0))
    tk.Entry(root, textvariable=day).pack()
    tk.Checkbutton(root, text="College Football Playoff only", variable=cfp).pack(anchor="w", padx=20)
    tk.Checkbutton(root, text="Use Odds API (may consume credits)", variable=odds).pack(anchor="w", padx=20)
    tk.Checkbutton(root, text="Use AI analysis", variable=ai).pack(anchor="w", padx=20)
    def submit():
        try:
            selected = date.fromisoformat(day.get().strip()) if day.get().strip() and sport.get() == "college" else None
            if odds.get() and not ai.get():
                raise ValueError("Verified mode requires AI. Uncheck Odds API for no-AI research.")
            result.append((sport.get(), selected, cfp.get() if sport.get() == "college" else False, not odds.get(), not ai.get()))
            root.destroy()
        except ValueError as exc:
            messagebox.showerror("Invalid selection", str(exc), parent=root)
    tk.Button(root, text="Continue", command=submit).pack(pady=12)
    root.mainloop()
    if not result:
        raise RuntimeError("Sport selection was cancelled.")
    return result[0]
