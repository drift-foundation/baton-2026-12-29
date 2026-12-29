"""Terminal display cells of text: the standard library only, so a plain `python3` tool can align columns (0JD)."""
import unicodedata


def cells(text):
    """Terminal display cells: wide and fullwidth characters take 2, combining
    and other zero-width characters 0, everything else 1 (02Y R4)."""
    return sum(0 if unicodedata.combining(char) or unicodedata.category(char) in ("Mn", "Me", "Cf")
               else 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in text)
