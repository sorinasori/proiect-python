import hashlib
import hmac
import os
import random
import re
import sqlite3
import sys
import tempfile
import time
from enum import Enum
from pathlib import Path

# CONFIGURARE SI NIVELURI
DB_PATH = Path("data") / "flower_memory.db"
MATCH_POINTS, MISMATCH_PENALTY, TIME_BONUS = 100, 10, 10
LEADERBOARD_SIZE = 10
USERNAME_MIN, USERNAME_MAX, PASSWORD_MIN = 3, 15, 4
PBKDF2_ITERATIONS = 200_000

FLORI = [
    "Trandafir", "Lalea", "Crin", "Orhidee", "Bujor",
    "Iris", "Lavanda", "Frezie", "Narcisa", "Magnolie",
]


class Level:
    def __init__(self, key, name, rows, cols, time_limit, multiplier):
        self.key, self.name = key, name
        self.rows, self.cols = rows, cols
        self.time_limit, self.multiplier = time_limit, multiplier

    def pairs(self):
        return (self.rows * self.cols) // 2


LEVELS = {
    "easy":   Level("easy",   "Ușor",  3, 4, 90, 1),
    "medium": Level("medium", "Mediu", 4, 4, 60, 2),
    "hard":   Level("hard",   "Greu",  4, 5, 75, 3),
}
DEFAULT_LEVEL = "medium"


# STRUCTURI DE DATE
class Record:
    def __repr__(self):
        c = ", ".join(f"{k}={v!r}" for k, v in vars(self).items())
        return f"{type(self).__name__}({c})"


class User(Record):
    def __init__(self, id, username):
        self.id, self.username = id, username


class GameRecord(Record):
    def __init__(self, level, moves, time_seconds, score, won, played_at):
        self.level, self.moves, self.time_seconds = level, moves, time_seconds
        self.score, self.won, self.played_at = score, won, played_at


class LeaderboardEntry(Record):
    def __init__(self, rank, username, best_score, best_time, wins):
        self.rank, self.username = rank, username
        self.best_score, self.best_time, self.wins = best_score, best_time, wins


class PlayerStats(Record):
    def __init__(self, games, wins, best_score, best_time):
        self.games, self.wins = games, wins
        self.best_score, self.best_time = best_score, best_time


# LOGICA JOCULUI
class CardState(Enum):
    HIDDEN, REVEALED, MATCHED = "hidden", "revealed", "matched"


class GameStatus(Enum):
    IN_PROGRESS, WON, LOST = "in_progress", "won", "lost"


class FlipResult(Enum):
    IGNORED, FIRST_REVEALED, MATCH, MISMATCH = "ignored", "first_revealed", "match", "mismatch"


class Card:
    def __init__(self, flower):
        self.flower = flower
        self.state = CardState.HIDDEN


class MemoryGame:
    def __init__(self, level, clock=time.monotonic, rng=None):
        self.level, self._clock = level, clock
        rng = rng or random.Random()
        symbols = FLORI[:level.pairs()] * 2
        rng.shuffle(symbols)
        self.cards = [Card(f) for f in symbols]

        self.moves = self.score = self.pairs_found = 0
        self.status = GameStatus.IN_PROGRESS
        self._first_index = self._pending = self._start_time = self._end_time = None

    def elapsed(self):
        if self._start_time is None:
            return 0.0
        return (self._end_time if self._end_time is not None else self._clock()) - self._start_time

    def time_left(self):
        return max(0.0, self.level.time_limit - self.elapsed())

    def update(self):
        if self.status == GameStatus.IN_PROGRESS and self._start_time is not None and self.elapsed() >= self.level.time_limit:
            self.status = GameStatus.LOST
            self._end_time = self._start_time + self.level.time_limit
        return self.status

    def flip(self, index):
        self.update()
        if self.status != GameStatus.IN_PROGRESS or self._pending is not None or not 0 <= index < len(self.cards):
            return FlipResult.IGNORED
        card = self.cards[index]
        if card.state != CardState.HIDDEN:
            return FlipResult.IGNORED

        if self._start_time is None:
            self._start_time = self._clock()
        card.state = CardState.REVEALED

        if self._first_index is None:
            self._first_index = index
            return FlipResult.FIRST_REVEALED

        first, self._first_index = self._first_index, None
        self.moves += 1

        if self.cards[first].flower == card.flower:
            self.cards[first].state = card.state = CardState.MATCHED
            self.pairs_found += 1
            self.score += MATCH_POINTS * self.level.multiplier
            if self.pairs_found == self.level.pairs():
                self.status = GameStatus.WON
                self._end_time = self._clock()
                self.score += int(self.time_left()) * TIME_BONUS * self.level.multiplier
            return FlipResult.MATCH

        self.score = max(0, self.score - MISMATCH_PENALTY)
        self._pending = (first, index)
        return FlipResult.MISMATCH

    def resolve_mismatch(self):
        if self._pending is None:
            return False
        for i in self._pending:
            self.cards[i].state = CardState.HIDDEN
        self._pending = None
        return True

    def has_pending_mismatch(self):
        return self._pending is not None

    def is_finished(self):
        return self.status != GameStatus.IN_PROGRESS

    def board_view(self):
        return [
            {"index": i, "state": c.state, "flower": None if c.state == CardState.HIDDEN else c.flower}
            for i, c in enumerate(self.cards)
        ]


# BAZA DE DATE
class Database:
    def __init__(self, path=DB_PATH):
        path = str(path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        with self.conn:
            self.conn.execute("""CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL, salt TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')))""")
            self.conn.execute("""CREATE TABLE IF NOT EXISTS games (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id),
                level TEXT NOT NULL, moves INTEGER NOT NULL, time_seconds REAL NOT NULL,
                score INTEGER NOT NULL, won INTEGER NOT NULL,
                played_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')))""")

    def execute(self, sql, params=()):
        with self.conn:
            return self.conn.execute(sql, params)

    def query_one(self, sql, params=()):
        return self.conn.execute(sql, params).fetchone()

    def query_all(self, sql, params=()):
        return self.conn.execute(sql, params).fetchall()

    def close(self):
        self.conn.close()


# AUTENTIFICARE
class AuthError(Exception):
    pass


class AuthService:
    def __init__(self, db, iterations=PBKDF2_ITERATIONS):
        self.db, self.iterations = db, iterations

    def validate_credentials(self, username, password):
        if not re.fullmatch(r"[A-Za-z0-9_]+", username or ""):
            raise AuthError("Numele poate conține doar litere, cifre și _.")
        if not USERNAME_MIN <= len(username) <= USERNAME_MAX:
            raise AuthError(f"Numele trebuie să aibă între {USERNAME_MIN} și {USERNAME_MAX} caractere.")
        if len(password or "") < PASSWORD_MIN:
            raise AuthError(f"Parola trebuie să aibă minimum {PASSWORD_MIN} caractere.")

    def _hash(self, password, salt):
        return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, self.iterations).hex()

    def register(self, username, password):
        self.validate_credentials(username, password)
        salt = os.urandom(16)
        try:
            cur = self.db.execute(
                "INSERT INTO users (username, password_hash, salt) VALUES (?, ?, ?)",
                (username, self._hash(password, salt), salt.hex()))
        except sqlite3.IntegrityError:
            raise AuthError("Numele de utilizator există deja.")
        return User(cur.lastrowid, username)

    def login(self, username, password):
        row = self.db.query_one("SELECT id, username, password_hash, salt FROM users WHERE username = ?", (username,))
        err = AuthError("Nume de utilizator sau parolă incorecte.")
        if row is None or not hmac.compare_digest(self._hash(password or "", bytes.fromhex(row["salt"])), row["password_hash"]):
            raise err
        return User(row["id"], row["username"])


# SCORURI SI CLASAMENT
class ScoreRepository:
    def __init__(self, db):
        self.db = db

    def save_result(self, user_id, game):
        if game.status == GameStatus.IN_PROGRESS:
            raise ValueError("Nu se poate salva o partidă neterminată.")
        self.db.execute(
            "INSERT INTO games (user_id, level, moves, time_seconds, score, won) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, game.level.key, game.moves, round(game.elapsed(), 2), game.score, int(game.status == GameStatus.WON)))

    def history(self, user_id, limit=None):
        sql = "SELECT level, moves, time_seconds, score, won, played_at FROM games WHERE user_id = ? ORDER BY id DESC"
        params = [user_id] + ([limit] if limit is not None else [])
        if limit is not None:
            sql += " LIMIT ?"
        return [GameRecord(r["level"], r["moves"], r["time_seconds"], r["score"], bool(r["won"]), r["played_at"])
                for r in self.db.query_all(sql, params)]

    def stats(self, user_id):
        r = self.db.query_one(
            "SELECT COUNT(*) AS g, COALESCE(SUM(won),0) AS w, "
            "COALESCE(MAX(CASE WHEN won=1 THEN score END),0) AS bs, "
            "MIN(CASE WHEN won=1 THEN time_seconds END) AS bt FROM games WHERE user_id = ?", (user_id,))
        return PlayerStats(r["g"], r["w"], r["bs"], r["bt"])

    def leaderboard(self, level=None, limit=LEADERBOARD_SIZE):
        sql = ("SELECT u.username, MAX(g.score) AS bs, MIN(g.time_seconds) AS bt, COUNT(*) AS w "
               "FROM games g JOIN users u ON u.id = g.user_id WHERE g.won = 1 ")
        params = [level] if level else []
        if level:
            sql += "AND g.level = ? "
        sql += "GROUP BY u.id ORDER BY bs DESC, bt ASC, u.username ASC LIMIT ?"
        params.append(limit)
        return [LeaderboardEntry(i, r["username"], r["bs"], r["bt"], r["w"])
                for i, r in enumerate(self.db.query_all(sql, params), start=1)]


# SERVICIU
class GameServiceError(Exception):
    pass


class GameService:
    def __init__(self, db_path=DB_PATH, clock=time.monotonic, rng=None, hash_iterations=None):
        self.db = Database(db_path)
        self.auth = AuthService(self.db, hash_iterations or PBKDF2_ITERATIONS)
        self.scores = ScoreRepository(self.db)
        self._clock, self._rng = clock, rng
        self.current_user = self.game = None
        self._saved = False

    def register(self, username, password):
        return self.auth.register(username, password)

    def login(self, username, password):
        self.current_user, self.game = self.auth.login(username, password), None
        return self.current_user

    def logout(self):
        self.current_user = self.game = None

    def is_logged_in(self):
        return self.current_user is not None

    def start_game(self, level_key=DEFAULT_LEVEL):
        self._require_login()
        if level_key not in LEVELS:
            raise GameServiceError(f"Nivel necunoscut: {level_key}")
        self.game, self._saved = MemoryGame(LEVELS[level_key], self._clock, self._rng), False
        return self.game

    def flip_card(self, index):
        res = self._require_game().flip(index)
        self._save_if_finished()
        return res

    def resolve_mismatch(self):
        return self._require_game().resolve_mismatch()

    def tick(self):
        st = self._require_game().update()
        self._save_if_finished()
        return st

    def my_history(self, limit=None):
        self._require_login()
        return self.scores.history(self.current_user.id, limit)

    def my_stats(self):
        self._require_login()
        return self.scores.stats(self.current_user.id)

    def leaderboard(self, level_key=None):
        return self.scores.leaderboard(level_key)

    def _save_if_finished(self):
        if self.game and self.game.is_finished() and not self._saved:
            self.scores.save_result(self.current_user.id, self.game)
            self._saved = True

    def _require_login(self):
        if not self.is_logged_in():
            raise GameServiceError("Trebuie să fii autentificat.")

    def _require_game(self):
        self._require_login()
        if self.game is None:
            raise GameServiceError("Nu există o partidă în desfășurare.")
        return self.game

    def close(self):
        self.db.close()


# TESTE AUTOMATE
class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, sec):
        self.now += sec


def _new_game(level="easy", clock=None):
    return MemoryGame(LEVELS[level], clock or FakeClock(), random.Random(1))


def _find_pair(g):
    seen = {}
    for i, c in enumerate(g.cards):
        if c.state == CardState.HIDDEN:
            if c.flower in seen:
                return seen[c.flower], i
            seen[c.flower] = i


def _find_mismatch(g):
    a = next(i for i, c in enumerate(g.cards) if c.state == CardState.HIDDEN)
    b = next(i for i, c in enumerate(g.cards) if c.state == CardState.HIDDEN and c.flower != g.cards[a].flower)
    return a, b


def _solve(flip_fn, g):
    while not g.is_finished():
        a, b = _find_pair(g)
        flip_fn(a)
        flip_fn(b)


def _expect(err, fn, *args):
    try:
        fn(*args)
    except err:
        return
    raise AssertionError(f"Se aștepta {err.__name__}")


def _make_svc(path=":memory:"):
    return GameService(path, FakeClock(), random.Random(3), hash_iterations=1000)


def _play_win(svc, level="easy", sec=10):
    svc.start_game(level)
    a, b = _find_pair(svc.game)
    svc.flip_card(a)
    svc.flip_card(b)
    svc._clock.advance(sec)
    _solve(svc.flip_card, svc.game)


def test_board_and_pairs():
    for lvl in LEVELS.values():
        g = MemoryGame(lvl, rng=random.Random(0))
        assert len(g.cards) == lvl.rows * lvl.cols
        for f in FLORI[:lvl.pairs()]:
            assert sum(c.flower == f for c in g.cards) == 2


def test_match_and_mismatch():
    g = _new_game()
    i, j = _find_mismatch(g)
    assert g.flip(i) == FlipResult.FIRST_REVEALED and g.flip(j) == FlipResult.MISMATCH
    assert g.flip(next(k for k, c in enumerate(g.cards) if c.state == CardState.HIDDEN)) == FlipResult.IGNORED
    g.resolve_mismatch()
    assert g.cards[i].state == g.cards[j].state == CardState.HIDDEN

    a, b = _find_pair(g)
    g.flip(a)
    assert g.flip(b) == FlipResult.MATCH and g.cards[a].state == g.cards[b].state == CardState.MATCHED
    assert g.flip(-1) == g.flip(999) == FlipResult.IGNORED


def test_win_timer_and_timeout():
    c = FakeClock()
    g = _new_game("easy", c)
    c.advance(500)
    assert g.elapsed() == 0
    a, b = _find_pair(g)
    g.flip(a)
    g.flip(b)
    c.advance(30)
    _solve(g.flip, g)
    assert g.status == GameStatus.WON and g.score == 6 * 100 + 60 * 10
    c.advance(500)
    assert g.elapsed() == 30

    c2 = FakeClock()
    g2 = _new_game("easy", c2)
    g2.flip(0)
    c2.advance(91)
    assert g2.update() == GameStatus.LOST and g2.time_left() == 0


def test_auth():
    auth = AuthService(Database(":memory:"), iterations=1000)
    u = auth.register("Ana_1", "parola")
    assert auth.login("Ana_1", "parola").id == u.id
    _expect(AuthError, auth.register, "ANA_1", "alta")
    _expect(AuthError, auth.register, "ab", "parola")
    _expect(AuthError, auth.register, "Ana2", "123")
    _expect(AuthError, auth.login, "Ana_1", "gresita")
    row = auth.db.query_one("SELECT password_hash FROM users")
    assert "parola" not in row["password_hash"]


def test_scores_leaderboard_and_persistence():
    with tempfile.TemporaryDirectory() as folder:
        p = Path(folder) / "test.db"
        svc = _make_svc(p)
        _expect(GameServiceError, svc.start_game, "easy")
        svc.register("ana", "parola")
        svc.register("dan", "parola")
        svc.login("ana", "parola")
        _play_win(svc, "easy", sec=60)
        svc.tick()
        assert len(svc.my_history()) == 1

        svc.login("dan", "parola")
        _play_win(svc, "easy", sec=5)
        top = svc.leaderboard("easy")
        assert [e.username for e in top] == ["dan", "ana"]
        svc.logout()
        _expect(GameServiceError, svc.my_history)
        svc.close()

        svc2 = _make_svc(p)
        svc2.login("ana", "parola")
        assert len(svc2.my_history()) == 1 and svc2.leaderboard()[0].username == "dan"
        svc2.close()


def run_tests():
    teste = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    esuate = 0
    for n, f in teste:
        try:
            f()
            print(f"  OK     {n}")
        except Exception as e:
            esuate += 1
            print(f"  ESUAT  {n}: {type(e).__name__}: {e}")
    print(f"\n{len(teste) - esuate}/{len(teste)} teste trecute.")
    return esuate == 0


# DEMO CONSOLA
def show_board(game):
    for i, c in enumerate(game.board_view()):
        txt = "?" if c["state"] == CardState.HIDDEN else c["flower"][:4]
        print(f"{txt:>5}", end="\n" if (i + 1) % game.level.cols == 0 else "")


def main():
    svc = GameService()
    print("=== FLOWER MEMORY GAME ===")
    while not svc.is_logged_in():
        ch = input("\n1) Login  2) Cont nou  0) Ieșire: ").strip()
        if ch == "0":
            return
        if ch not in ("1", "2"):
            continue
        u, p = input("Nume: ").strip(), input("Parola: ")
        try:
            if ch == "2":
                svc.register(u, p)
                print("Cont creat. Acum te poți autentifica.")
            else:
                svc.login(u, p)
        except AuthError as e:
            print("Eroare:", e)

    while True:
        ch = input("\n1) Joc  2) Istoricul meu  3) Top jucători  0) Ieșire: ").strip()
        if ch == "1":
            lvl = input(f"Nivel {list(LEVELS)}: ").strip() or DEFAULT_LEVEL
            try:
                game = svc.start_game(lvl)
            except GameServiceError as e:
                print("Eroare:", e)
                continue
            while svc.tick() == GameStatus.IN_PROGRESS:
                show_board(game)
                print(f"Timp: {game.time_left():.0f}s | Mutări: {game.moves} | Scor: {game.score}")
                try:
                    res = svc.flip_card(int(input("Poziția cărții (0..): ")))
                except ValueError:
                    continue
                if res == FlipResult.MISMATCH:
                    show_board(game)
                    svc.resolve_mismatch()
            print("AI CÂȘTIGAT!" if game.status == GameStatus.WON else "Timp expirat!", f"Scor: {game.score}")
        elif ch == "2":
            for r in svc.my_history(10):
                print(r)
            print(svc.my_stats())
        elif ch == "3":
            for e in svc.leaderboard():
                print(f"{e.rank}. {e.username:<15} {e.best_score:>6} pct  {e.best_time}s")
        elif ch == "0":
            break
    svc.close()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        sys.exit(0 if run_tests() else 1)
    main()
