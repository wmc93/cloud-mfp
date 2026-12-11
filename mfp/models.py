"""Option models shared by the server, the agent and the MCP server."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Duplex = Literal["one-sided", "long-edge", "short-edge"]
Paper = Literal["A4", "A5", "A6", "B5", "Letter", "Legal"]
FitMode = Literal["fit", "fill", "none"]
ScanMode = Literal["color", "gray", "bw"]
ScanFormat = Literal["pdf", "png", "jpg"]


class PrintOptions(BaseModel):
    copies: int = Field(1, ge=1, le=99)
    color: bool = True
    duplex: Duplex = "one-sided"
    paper: Paper = "A4"
    quality: Literal["normal", "high"] = "normal"
    fit: FitMode = "fit"
    page_from: int | None = Field(None, ge=1)
    page_to: int | None = Field(None, ge=1)


class ScanOptions(BaseModel):
    dpi: int = Field(200, ge=50, le=1200)
    mode: ScanMode = "color"
    format: ScanFormat = "pdf"
    autocrop: bool = False
    source: Literal["auto", "epson", "escl"] = "auto"


JobState = Literal["held", "queued", "sent", "spooled", "printing", "printed", "failed", "canceled"]
ScanState = Literal["requested", "scanning", "completed", "failed"]
