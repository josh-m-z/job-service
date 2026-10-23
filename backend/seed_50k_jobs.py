import uuid
from datetime import datetime, timedelta, timezone

from backend.db import get_connection # specifiy where importing from, only db means a top level file from the root, but db is inside backend so it doesnt work
from psycopg.types.json import Jsonb

JOB_COUNT = 50000
BATCH_SIZE = 1000

# make a list of the stauses and use to to make the jobs with varying statuses
# use parenth for this specific groupsing of many list items generated
statuses = (
    ["succeeded"] * 35000
    + ["failed"] * 10000
    + ["queued"] * 4000
    + ["running"] * 1000
)

# function that will make the jobs
def seed():

    try:
        with get_connection() as connection:
            with connection.cursor() as cursor:
                now = datetime.now(timezone.utc)
                # the three inside range mean start, stop, step. so starts at 0 here, goes to the batch size and processes that
                for start in range(0, JOB_COUNT, BATCH_SIZE):
                    rows = []

                    # the min with batchsize + start checks if there is overflow pass the JOB_COUNT and it chooses jobcount for the final range. statusses coming form the list we made before
                    for i in range(start, min(start + BATCH_SIZE, JOB_COUNT)):
                        rows.append((
                            uuid.uuid4(),
                            "synthetic_benchmark",
                            Jsonb({"benchmark": True}),
                            statuses[i],
                            now - timedelta(seconds=i * 10)
                        ))

                        # execute many uses the list given to iterate and apply throguh this insert into jobs
                    cursor.executemany(
                        """
                        INSERT INTO jobs (
                            id,
                            job_type,
                            payload,
                            status,
                            created_at
                            )
                            VALUES (%s, %s, %s, %s, %s)
                        """,
                        rows # no parenth needed since it's already a tuple, which uses parenth and is immutable
                    )
        print(f"Created {JOB_COUNT} synthetic jobs.")
    finally:
        connection.close()

if __name__ == "__main__":
    seed()
