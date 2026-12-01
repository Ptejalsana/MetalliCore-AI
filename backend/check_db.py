
import os
import psycopg
from dotenv import load_dotenv

# Load the exact backend .env file
load_dotenv(".env", override=True)

print("Checking PostgreSQL configuration...")
print("User:", os.getenv("DB_USER"))
print("Host:", os.getenv("DB_HOST"))
print("Port:", os.getenv("DB_PORT"))
print("Database:", os.getenv("DB_NAME"))
print("Password loaded:", bool(os.getenv("DB_PASSWORD")))

try:
    # Connect directly, bypassing SQLAlchemy
    connection = psycopg.connect(
        dbname=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        host="127.0.0.1",
        port=5432,
        connect_timeout=5
    )

    print("\nSUCCESS: Direct PostgreSQL connection!")

    cursor = connection.cursor()
    cursor.execute("SELECT current_database(), current_user;")

    result = cursor.fetchone()

    print("Database:", result[0])
    print("User:", result[1])

    cursor.close()
    connection.close()

except Exception as error:
    print("\nDIRECT CONNECTION FAILED:")
    print(type(error).__name__)
    print(str(error))
