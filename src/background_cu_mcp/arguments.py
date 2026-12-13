"""Validate external tool arguments once, before entering the session runtime."""

from typing import Annotated, Literal
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


Reference = Annotated[str, Field(min_length=1, max_length=100)]
Pixel = Annotated[int, Field(ge=0, le=8191)]
Key = Literal[
    "Enter", "Escape", "Tab", "Backspace", "Delete", "Home", "End",
    "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown",
]


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Empty(Arguments):
    pass


class Open(Arguments):
    application_id: Reference | None = None
    executable: Annotated[str, Field(min_length=1, max_length=4096)] | None = None

    @model_validator(mode="after")
    def one_application(self):
        if (self.application_id is None) == (self.executable is None):
            raise ValueError("Provide one application ID or absolute local GUI executable path")
        return self


class State(Arguments):
    session_id: Reference | None = None
    window_id: Reference | None = None
    include_image: bool = True
    wait_ms: Annotated[int, Field(ge=0, le=1000)] = 0


class Session(Arguments):
    session_id: Reference


class Action(Arguments):
    window_id: Reference
    frame_id: Reference


class Click(Action):
    x: Pixel
    y: Pixel
    button: Literal["left", "right"] = "left"
    click_count: Annotated[int, Field(ge=1, le=2)] = 1


class Text(Action):
    text: Annotated[str, Field(min_length=1, max_length=512)]

    @field_validator("text")
    @classmethod
    def printable(cls, value: str) -> str:
        if any(not char.isprintable() or unicodedata.category(char) in {"Cf", "Cs"} for char in value):
            raise ValueError("Only printable literal text is supported")
        return value


class PressKey(Action):
    key: Key


class Scroll(Action):
    x: Pixel
    y: Pixel
    delta_y: Annotated[int, Field(ge=-3, le=3)]

    @field_validator("delta_y")
    @classmethod
    def nonzero(cls, value: int) -> int:
        if value == 0:
            raise ValueError("A nonzero wheel delta is required")
        return value


TOOLS: dict[str, tuple[type[Arguments], str]] = {
    "list_apps": (Empty, "List launch shortcuts and this chat's approved programs. Other local GUI programs can be requested by executable path."),
    "open_session": (Open, "Open or inspect one owned session. Provide an application_id from list_apps or an absolute local GUI .exe path for user approval. Never attaches personal windows."),
    "get_state": (State, "Read session/windows and optionally one PNG. Copy its returned IDs before acting."),
    "click": (Click, "Click one point in the current window image; returns a receipt and a fresh PNG."),
    "type_text": (Text, "Insert printable text at the frame-bound focus; returns a fresh PNG. No replacement."),
    "press_key": (PressKey, "Send one advertised editing/navigation key to the frame-bound focus; returns a fresh PNG."),
    "scroll": (Scroll, "Scroll vertically at one image point, at most three notches; returns a fresh PNG."),
    "cancel": (Session, "Persist cancellation and stop subsequent input. Does not undo earlier input."),
    "close_session": (Session, "Close the owned session normally and report cleanup. Never clears unknown effects."),
}
