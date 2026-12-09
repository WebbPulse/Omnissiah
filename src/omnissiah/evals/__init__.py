"""The agent eval harness: golden tickets, record and replay of SME turns, and scoring.

A golden ticket pairs a tracker ticket with the behaviours that pass it. A live run sends
each ticket to an SME on a real model through `Recorder`, scores the turn and can save it
as a `Cassette`. A replay runs the same turn through `Replayer` with no model, so changes
to the tool surface, the scorer or the corpus are tested on every CI run for free.
"""

from omnissiah.evals.cassette import (
    Cassette,
    CassetteError,
    Fingerprint,
    TextStep,
    ToolCall,
    TurnEnd,
    cassette_path,
    fingerprint,
    load_cassette,
    save_cassette,
)
from omnissiah.evals.clients import Observation, Recorder, Replayer, ToolSurface
from omnissiah.evals.golden import Behaviour, CorpusError, GoldenTicket, load_corpus, parse_ticket
from omnissiah.evals.scoring import Report, Score, classify, score

__all__ = [
    "Behaviour",
    "Cassette",
    "CassetteError",
    "CorpusError",
    "Fingerprint",
    "GoldenTicket",
    "Observation",
    "Recorder",
    "Replayer",
    "Report",
    "Score",
    "TextStep",
    "ToolCall",
    "ToolSurface",
    "TurnEnd",
    "cassette_path",
    "classify",
    "fingerprint",
    "load_cassette",
    "load_corpus",
    "parse_ticket",
    "save_cassette",
    "score",
]
