from sqlalchemy.dialects.postgresql import insert

from app.db import Merchant, Session


def seed(db):
    for code, name, vertical, minutes in [
        ("REST001", "Pizza Palace", "restaurant", 1440),
        ("GROC001", "Fresh Mart", "grocery", 30),
        ("PHAR001", "City Pharmacy", "pharmacy", 15),
    ]:
        db.execute(
            insert(Merchant)
            .values(
                external_id=code,
                name=name,
                vertical=vertical,
                freshness_threshold_minutes=minutes,
                partner_type="restaurant_pos" if vertical == "restaurant" else "retail_grocery",
            )
            .on_conflict_do_nothing(index_elements=["external_id"])
        )


if __name__ == "__main__":
    with Session.begin() as db:
        seed(db)
