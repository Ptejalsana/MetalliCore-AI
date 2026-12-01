
import os
from dotenv import load_dotenv
from sqlalchemy import create_engine, URL, text

load_dotenv(".env", override=True)

try:
    db_url = URL.create(
        drivername="postgresql+psycopg",
        username=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        host="127.0.0.1",
        port=5432,
        database=os.getenv("DB_NAME")
    )

    engine = create_engine(db_url, pool_pre_ping=True)

    with engine.connect() as connection:
        result = connection.execute(
            text("SELECT current_database()")
        )

        print("SQLALCHEMY CONNECTION SUCCESSFUL!")
        print("Database:", result.scalar())

    engine.dispose()

except Exception as error:
    print("SQLALCHEMY CONNECTION FAILED!")
    print(type(error).__name__)
    print(str(error))
