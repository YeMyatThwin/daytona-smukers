"""Fake demo people. `python -m app.models.seed` lists the unused enrolment codes."""
import csv
import secrets

from sqlmodel import SQLModel, select

from app.config import ROOT
from app.models import Block, Caregiver, CoolPlace, Resident, Volunteer, engine, session

NAMES = ["Tan Mei Lan", "Rahman Yusof", "Lim Ah Kow", "Siti Aminah", "Muthu Raman", "Wong Siew Eng", "Goh Boon Teck",
         "Kamala Devi", "Ong Bee Choo", "Hassan Ali", "Chua Geok Lin", "Pillai Suresh", "Lee Kim Huat", "Noraini Osman",
         "Teo Swee Lian", "Lakshmi Nair", "Ng Cheng Hock", "Zainab Salleh", "Koh Poh Suan", "David Pereira"]
LANGS = ["zh", "ms", "zh", "ms", "ta", "zh", "en", "ta", "zh", "ms", "zh", "ta", "en", "ms", "zh", "ta", "zh", "ms", "en", "en"]


def _rows(name):
    with open(ROOT / "data/static" / name) as f:
        yield from csv.DictReader(f)


def seed(eng=None) -> None:
    with session(eng) as s:
        if s.exec(select(Block)).first():
            return
        blocks = [Block(id=r["block_id"], address=r["address"], lat=float(r["lat"]), lon=float(r["lon"]),
                        heat_offset=float(r["heat_offset"])) for r in _rows("block_offsets.csv")]
        s.add_all(blocks)
        s.add_all(CoolPlace(name=r["name"], lat=float(r["lat"]), lon=float(r["lon"]), opens=r["opens"],
                            closes=r["closes"]) for r in _rows("cool_places.csv"))
        carers = [Caregiver(name=f"Caregiver {i + 1}", enrol_code=secrets.token_urlsafe(9)) for i in range(10)]
        s.add_all(carers)
        s.flush()
        for i, (name, lang) in enumerate(zip(NAMES, LANGS)):
            s.add(Resident(name=name, unit=f"#{i % 12 + 2:02d}-{101 + i * 7}", block_id=blocks[i % 3].id, language=lang,
                           age_band=["75-84", "65-74", "85+", "65-74"][i % 4], lives_alone=i % 3 == 0, no_aircon=i % 2 == 0,
                           mobility_needs=i % 5 == 0, wants_voice=i % 2 == 0, enrol_code=secrets.token_urlsafe(9),
                           caregiver_id=carers[i // 2].id if i % 2 == 0 else None))
        s.add_all(Volunteer(name=f"Volunteer {i + 1}", block_id=blocks[i % 3].id, vetted=True,
                            enrol_code=secrets.token_urlsafe(9)) for i in range(5))
        s.commit()


if __name__ == "__main__":
    SQLModel.metadata.create_all(engine)
    seed()
    with session() as db:
        for m in (Resident, Caregiver, Volunteer):
            for p in db.exec(select(m).where(m.enrol_code.is_not(None))).all():
                print(f"{m.__name__:10} {p.name:16} {getattr(p, 'block_id', ''):6} {p.enrol_code}")
