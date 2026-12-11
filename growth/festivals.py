"""Indian festivals and observances used by the AI content planner.

Lunar festivals can shift by a day by region; moon-sighted ones are marked approximate.
shortcut: hand-kept table through Dec 2027, extend it every year (sources: drikpanchang/astrosage).
"""

from datetime import date, timedelta

FESTIVALS: dict[date, str] = {
    date(2026, 12, 25): "Christmas",
    date(2026, 12, 31): "New Year's Eve",
    date(2027, 1, 1): "New Year's Day",
    date(2027, 1, 13): "Lohri",
    date(2027, 1, 15): "Makar Sankranti / Pongal",
    date(2027, 1, 26): "Republic Day",
    date(2027, 2, 11): "Vasant Panchami",
    date(2027, 2, 14): "Valentine's Day",
    date(2027, 3, 6): "Maha Shivaratri",
    date(2027, 3, 8): "International Women's Day",
    date(2027, 3, 10): "Eid al-Fitr (approx., moon sighting)",
    date(2027, 3, 21): "Holika Dahan",
    date(2027, 3, 22): "Holi",
    date(2027, 4, 14): "Baisakhi / Ambedkar Jayanti",
    date(2027, 4, 15): "Ram Navami",
    date(2027, 5, 9): "Mother's Day",
    date(2027, 5, 17): "Eid al-Adha (approx., moon sighting)",
    date(2027, 6, 20): "Father's Day",
    date(2027, 6, 21): "International Yoga Day",
    date(2027, 8, 15): "Independence Day",
    date(2027, 8, 17): "Raksha Bandhan",
    date(2027, 8, 24): "Janmashtami",
    date(2027, 9, 4): "Ganesh Chaturthi",
    date(2027, 9, 5): "Teachers' Day",
    date(2027, 9, 30): "Sharad Navratri begins",
    date(2027, 10, 2): "Gandhi Jayanti",
    date(2027, 10, 9): "Dussehra",
    date(2027, 10, 18): "Karwa Chauth",
    date(2027, 10, 27): "Dhanteras",
    date(2027, 10, 29): "Diwali",
    date(2027, 10, 31): "Bhai Dooj",
    date(2027, 11, 4): "Chhath Puja",
    date(2027, 11, 14): "Children's Day / Guru Nanak Jayanti",
    date(2027, 12, 25): "Christmas",
    date(2027, 12, 31): "New Year's Eve",
}


def festivals_between(start: date, days: int) -> list[dict]:
    """Festivals from start (inclusive) for the next `days` days, as [{date, name}]."""
    end = start + timedelta(days=days)
    return [{"date": d.isoformat(), "name": name} for d, name in sorted(FESTIVALS.items()) if start <= d < end]
