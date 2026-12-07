from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.models.database_models import Customer

def get_customer_by_id(db: Session, customer_id: int):
    return db.query(Customer).filter(Customer.id == customer_id).first()

def update_customer_email(db: Session, customer_id: int, new_email: str) -> dict:
    # Basic validation is expected to be done prior or here
    if "@" not in new_email:
        raise ValueError("Invalid email format")

    customer = get_customer_by_id(db, customer_id)
    if not customer:
        raise ValueError(f"Customer {customer_id} was not found.")

    in_use = db.query(Customer.id).filter(Customer.email == new_email, Customer.id != customer_id).first()
    if in_use:
        raise ValueError("That email address is already used by another customer.")

    customer.email = new_email
    try:
        db.commit()
    except IntegrityError:
        # Another request claimed the address between the check and the commit.
        db.rollback()
        raise ValueError("That email address is already used by another customer.")
    db.refresh(customer)

    return {
        "customer_id": customer.id,
        "status": "UPDATED"
    }
