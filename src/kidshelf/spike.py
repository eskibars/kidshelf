"""Feasibility spike: can we find, borrow and download kids' graphic novels
in a format KOReader + acsm.koplugin can open?

Public (no login). Name libraries by key (`kidshelf find-library "suburb"`):
  kidshelf-spike -l KEY [-l KEY2] libraries                # check the keys resolve
  kidshelf-spike -l KEY survey                             # kids' comics by format
  kidshelf-spike -l KEY check "dog man" "hilda"            # look up specific titles
  kidshelf-spike -l KEY adobe-comics                       # kids' comics you *can* get

Account actions moved to the `kidshelf` CLI and server.
"""

from __future__ import annotations

import argparse

from .overdrive import ADOBE_FORMATS, COMICS_SUBJECT, KOREADER_FORMATS, OverDrive, Title

# name -> search key (Thunder `preferredKey`), filled from -l/--library.
LIBRARIES: dict[str, str] = {}


def fmt_title(t: Title) -> str:
    mark = "OK " if t.koreader_ok else "-- "
    avail = (
        "always available"
        if t.available and t.owned_copies is None
        else f"available {t.available_copies}/{t.owned_copies}"
        if t.available
        else f"waitlist ~{t.wait_days}d" if t.wait_days else "waitlist"
    )
    fmts = ",".join(f.replace("ebook-", "") for f in t.formats)
    return f"  {mark}{t.title[:48]:<48} {avail:<18} id={t.id:<9} [{fmts}]"


def cmd_libraries(od: OverDrive, _: argparse.Namespace) -> None:
    for name, key in LIBRARIES.items():
        try:
            lib = od.library(key)
            print(f"{name:<24} key={key:<15} name={lib.get('name')!r} status={lib.get('status')}")
        except Exception as e:  # noqa: BLE001
            print(f"{name:<24} key={key:<15} ERROR {e}")


def cmd_survey(od: OverDrive, _: argparse.Namespace) -> None:
    print("Kids' (juvenile) comics & graphic novels, ebook formats:\n")
    for name, key in LIBRARIES.items():
        for only_avail in (False, True):
            total, counts = od.format_counts(
                key, subject=COMICS_SUBJECT, maturity="juvenile", only_available=only_avail
            )
            adobe = sum(counts.get(f, 0) for f in ADOBE_FORMATS)
            label = "available now" if only_avail else "whole collection"
            pct = f"{100 * adobe / total:.0f}%" if total else "-"
            print(
                f"{name:<24} {label:<17} total={total:<5} "
                f"adobe(epub+pdf)={adobe:<4} ({pct})  kindle={counts.get('ebook-kindle', 0):<5} "
                f"libby-only={counts.get('ebook-overdrive', 0)}"
            )
    print("\nadobe = usable on KOReader. Titles can have both EPUB and PDF, so it may overcount slightly.")


def cmd_check(od: OverDrive, args: argparse.Namespace) -> None:
    for q in args.queries:
        print(f'\n=== "{q}"')
        for name, key in LIBRARIES.items():
            titles, data = od.search(key, q, per_page=args.limit)
            print(f"{name} ({data.get('totalItems', 0)} matches)")
            for t in titles:
                print(fmt_title(t))


def cmd_adobe_comics(od: OverDrive, args: argparse.Namespace) -> None:
    for name, key in LIBRARIES.items():
        titles, data = od.search(
            key,
            subject=COMICS_SUBJECT,
            maturity="juvenile",
            formats=list(KOREADER_FORMATS),
            only_available=args.available,
            sort="mostpopular",
            per_page=args.limit,
        )
        print(f"\n=== {name}: {data.get('totalItems', 0)} kids' comics in a KOReader format")
        for t in titles:
            print(fmt_title(t) + (f"  ({t.series})" if t.series else ""))


def main() -> None:
    p = argparse.ArgumentParser(prog="kidshelf-spike", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    p.add_argument("-l", "--library", action="append", required=True,
                   help="library key to survey (repeatable)")
    sub.add_parser("libraries")
    sub.add_parser("survey")
    c = sub.add_parser("check")
    c.add_argument("queries", nargs="+")
    c.add_argument("--limit", type=int, default=6)
    a = sub.add_parser("adobe-comics")
    a.add_argument("--available", action="store_true", help="only titles available now")
    a.add_argument("--limit", type=int, default=30)

    args = p.parse_args()
    public = {"libraries": cmd_libraries, "survey": cmd_survey,
              "check": cmd_check, "adobe-comics": cmd_adobe_comics}
    LIBRARIES.update({key: key for key in args.library})
    public[args.cmd](OverDrive(), args)


if __name__ == "__main__":
    main()
