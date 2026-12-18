"""TikTok: manual queue.

TikTok's Direct Post guidelines exclude internal-only upload utilities, so the system does not post to TikTok
itself. It prepares an export package (the rendered file plus caption, hashtags and disclosure) that a person
uploads in the TikTok app or an approved scheduler, then records the URL in the dashboard. Check the Content
Sharing Guidelines and Creator Rewards rules (videos over one minute) before launch.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ExportPackage:
    storage_key: str
    caption: str
    hashtags: list[str]
    disclosure: str | None
    notes: list[str]

    def as_dict(self) -> dict:
        return {"storage_key": self.storage_key, "caption": self.caption, "hashtags": self.hashtags,
                "disclosure": self.disclosure, "notes": self.notes}


def export_package(*, storage_key: str, title: str, description: str, hashtags: list[str], disclosure: str | None,
                   duration_s: float) -> ExportPackage:
    caption = title if not disclosure else f"{disclosure} {title}"
    notes = ["Turn on TikTok's content disclosure / paid partnership setting." if disclosure else
             "No paid relationship: leave the disclosure setting off."]
    if duration_s < 60:
        notes.append("Under one minute: not eligible for Creator Rewards; fine for reach and campaign views.")
    return ExportPackage(storage_key, (caption + "\n\n" + description)[:2200], hashtags, disclosure, notes)
