import argparse
import sys
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import (
    MetaData,
    Table,
    create_engine,
    event,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import URL, make_url

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import models  # noqa: E402,F401
from app.extensions import db  # noqa: E402

BATCH_SIZE = 500
DEFAULT_SOURCE = ROOT / "instance" / "database.db"


def project_ref_from_url(url):
    if url.host and url.host.endswith(".supabase.co"):
        return url.host.removesuffix(".supabase.co")
    if url.username and url.username.startswith("postgres."):
        return url.username.removeprefix("postgres.")
    return None


def get_target_url(parser):
    database_url = dotenv_values(ROOT / ".env").get("DATABASE_URL")
    if not database_url:
        parser.error("DATABASE_URL is missing from .env.")

    url = make_url(database_url)
    if url.get_backend_name() != "postgresql":
        parser.error("DATABASE_URL must point to PostgreSQL.")
    if not url.host or not (
        url.host.endswith(".supabase.co")
        or url.host.endswith(".pooler.supabase.com")
    ):
        parser.error("DATABASE_URL host is not recognized as a Supabase endpoint.")
    if url.drivername in ("postgres", "postgresql"):
        url = url.set(drivername="postgresql+psycopg")
    return url


def main():
    parser = argparse.ArgumentParser(
        description="Safely copy application rows from SQLite to an empty Supabase database."
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=DEFAULT_SOURCE,
        help=f"SQLite source database (default: {DEFAULT_SOURCE})",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Copy rows. Without this flag, only inspect the source and destination.",
    )
    parser.add_argument(
        "--expected-project-ref",
        help="Required with --apply; must match the Supabase project ref.",
    )
    args = parser.parse_args()

    source_path = args.source.resolve()
    if not source_path.is_file():
        parser.error(f"SQLite source database does not exist: {source_path}")

    target_url = get_target_url(parser)
    project_ref = project_ref_from_url(target_url)
    if args.apply:
        if not args.expected_project_ref:
            parser.error("--expected-project-ref is required with --apply.")
        if project_ref != args.expected_project_ref:
            parser.error(
                "The project ref in DATABASE_URL does not match "
                "--expected-project-ref."
            )

    tables = db.metadata.sorted_tables
    table_names = {table.name for table in tables}
    source_engine = create_engine(
        URL.create("sqlite", database=str(source_path)),
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(source_engine, "connect")
    def set_source_read_only(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA query_only = ON")
        cursor.close()

    target_engine = create_engine(
        target_url,
        connect_args={"connect_timeout": 10},
        pool_pre_ping=True,
    )

    try:
        with source_engine.connect() as source, target_engine.connect() as target:
            source_inspector = inspect(source)
            target_inspector = inspect(target)
            source_table_names = set(source_inspector.get_table_names())
            target_table_names = set(target_inspector.get_table_names(schema="public"))

            missing_source_tables = table_names - source_table_names
            missing_target_tables = table_names - target_table_names
            if missing_source_tables:
                parser.error(
                    "Source database is missing application tables: "
                    + ", ".join(sorted(missing_source_tables))
                )
            if missing_target_tables:
                parser.error(
                    "Supabase schema is missing application tables; apply "
                    "Flask-Migrate first: "
                    + ", ".join(sorted(missing_target_tables))
                )

            source_counts = {}
            target_counts = {}
            source_columns = {}
            source_meta = MetaData()

            for table in tables:
                reflected_source = Table(
                    table.name, source_meta, autoload_with=source
                )
                source_column_names = set(reflected_source.c.keys())
                source_columns[table.name] = source_column_names

                missing_columns = {
                    column.name for column in table.columns
                } - source_column_names
                unsupported = [
                    column.name
                    for column in table.columns
                    if column.name in missing_columns
                    and not (
                        column.nullable
                        or column.default is not None
                        or column.server_default is not None
                    )
                ]
                if unsupported:
                    parser.error(
                        f"Source table {table.name} lacks required columns: "
                        + ", ".join(sorted(unsupported))
                    )

                target_column_names = {
                    column["name"]
                    for column in target_inspector.get_columns(
                        table.name, schema="public"
                    )
                }
                missing_target_columns = {
                    column.name for column in table.columns
                } - target_column_names
                if missing_target_columns:
                    parser.error(
                        f"Supabase table {table.name} lacks columns: "
                        + ", ".join(sorted(missing_target_columns))
                    )

                source_counts[table.name] = source.execute(
                    select(func.count()).select_from(reflected_source)
                ).scalar_one()
                target_counts[table.name] = target.execute(
                    text(f'SELECT COUNT(*) FROM public."{table.name}"')
                ).scalar_one()

            print(f"SQLite source: {source_path}")
            print(f"Supabase project ref: {project_ref or 'not identifiable'}")
            print("Rows by application table (SQLite -> Supabase):")
            for table in tables:
                print(
                    f"  {table.name}: "
                    f"{source_counts[table.name]} -> {target_counts[table.name]}"
                )

            missing_source_fields = {
                table.name: sorted(
                    {column.name for column in table.columns}
                    - source_columns[table.name]
                )
                for table in tables
            }
            missing_source_fields = {
                name: columns
                for name, columns in missing_source_fields.items()
                if columns
            }
            if missing_source_fields:
                print("New nullable/defaulted fields will use their model defaults:")
                for name, columns in missing_source_fields.items():
                    print(f"  {name}: {', '.join(columns)}")

            unmodeled_tables = source_table_names - table_names - {"alembic_version"}
            if unmodeled_tables:
                print(
                    "Unmodeled source tables will not be copied: "
                    + ", ".join(sorted(unmodeled_tables))
                )

            if not args.apply:
                print("Dry run only. No Supabase data was changed.")
                return

            nonempty = [
                name for name, count in target_counts.items() if count != 0
            ]
            if nonempty:
                parser.error(
                    "Refusing to copy because destination tables are not empty: "
                    + ", ".join(nonempty)
                )

        with source_engine.connect() as source, target_engine.begin() as target:
            source_meta = MetaData()
            for table in tables:
                reflected_source = Table(
                    table.name, source_meta, autoload_with=source
                )
                result = source.execution_options(stream_results=True).execute(
                    select(reflected_source)
                )
                destination_columns = {column.name for column in table.columns}

                while rows := result.fetchmany(BATCH_SIZE):
                    batch = [
                        {
                            name: row._mapping[name]
                            for name in row._mapping.keys()
                            if name in destination_columns
                        }
                        for row in rows
                    ]
                    target.execute(table.insert(), batch)

            preparer = target_engine.dialect.identifier_preparer
            for table in tables:
                for column in table.primary_key.columns:
                    if not column.autoincrement:
                        continue

                    sequence = target.execute(
                        text(
                            "SELECT pg_get_serial_sequence(:table_name, :column_name)"
                        ),
                        {
                            "table_name": f"public.{table.name}",
                            "column_name": column.name,
                        },
                    ).scalar_one()
                    if not sequence:
                        continue

                    qualified_table = (
                        f'{preparer.quote_schema("public")}.'
                        f"{preparer.quote(table.name)}"
                    )
                    quoted_column = preparer.quote(column.name)
                    target.execute(
                        text(
                            f"SELECT setval(CAST(:sequence AS regclass), "
                            f"COALESCE(MAX({quoted_column}), 1), "
                            f"MAX({quoted_column}) IS NOT NULL) "
                            f"FROM {qualified_table}"
                        ),
                        {"sequence": sequence},
                    )

            for table in tables:
                copied_count = target.execute(
                    text(f'SELECT COUNT(*) FROM public."{table.name}"')
                ).scalar_one()
                if copied_count != source_counts[table.name]:
                    raise RuntimeError(
                        f"Row count mismatch for {table.name}: "
                        f"source={source_counts[table.name]}, "
                        f"destination={copied_count}"
                    )

        print("Copy completed; destination row counts match the SQLite source.")
    finally:
        source_engine.dispose()
        target_engine.dispose()


if __name__ == "__main__":
    main()
