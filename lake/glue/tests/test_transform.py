from datetime import datetime
from decimal import Decimal

import pytest
from pyspark.sql import SparkSession
from transform import add_lineage, clean_energy_prices, add_year



SOURCE_FILE = (
  "s3://bucket/raw/file_library/EnergyPrices_12.1.D_r3.1/month=2026_07/"
  "updated_at=20260715T173600Z/2026_07_EnergyPrices_12.1.D_r3.1.csv"
)

@pytest.fixture(scope="session")
def spark():
  session = (
    SparkSession.builder
    .master("local[1]")  # pyright: ignore[reportAttributeAccessIssue]
    .appName("transform-tests")
    .config("spark.sql.session.timeZone", "UTC")
    .getOrCreate()
  )
  yield session
  session.stop()


def test_add_lineage_parses_updated_at_from_path(spark):

  df = spark.createDataFrame([(SOURCE_FILE,)], ["source_file"])

  row = add_lineage(df).collect()[0]

  assert row["file_updated_at"] == datetime(2026, 7, 15, 17, 36, 0)



@pytest.mark.parametrize(
  "source_file",
  [
    "s3://bucket/raw/file_library/no_version_here.csv",
    "s3://bucket/updated_at=20261399T173600Z/file.csv",
  ],
)
def test_add_lineage_returns_null_when_path_has_no_valid_version(spark, source_file):
  df = spark.createDataFrame([(source_file,)], ["source_file"])

  row = add_lineage(df).collect()[0]

  assert row["file_updated_at"] is None



RAW_PRICE = {
  "InstanceCode": "79b4c1d8a803d3f945e43a0ac4a9f84c",
  "DateTime(UTC)": "2026-07-01 00:00:00",
  "ResolutionCode": "PT60M",
  "AreaCode": "10YPT-REN------W",
  "AreaDisplayName": "Portugal (PT)",
  "AreaTypeCode": "BZN",
  "AreaMapCode": "PT",
  "ContractType": "Day-ahead",
  "Sequence": " ",
  "Price[Currency/MWh]": "-7.40",
  "Currency": "EUR",
  "UpdateTime(UTC)": "2026-06-30 11:15:15",
  "source_file": SOURCE_FILE,
}


def test_clean_energy_prices_casts_types_and_keeps_every_row(spark):
  df = spark.createDataFrame([RAW_PRICE, {**RAW_PRICE, "Sequence": "2"}])

  result = clean_energy_prices(add_lineage(df))

  assert dict(result.dtypes)["price"] == "decimal(12,4)"
  assert dict(result.dtypes)["auction_sequence"] == "int"

  rows = result.orderBy("auction_sequence").collect()
  assert len(rows) == 2
  assert rows[0]["auction_sequence"] is None
  assert rows[1]["auction_sequence"] == 2
  assert rows[0]["datetime_utc"] == datetime(2026, 7, 1, 0, 0, 0)
  assert rows[0]["price"] == Decimal("-7.40")
  assert rows[0]["source_updated_at"] == datetime(2026, 6, 30, 11, 15, 15)



def test_add_year_uses_the_utc_year(spark):
  df = spark.createDataFrame([(datetime(2025, 12, 31, 23, 30),)], ["datetime_utc"])

  row = add_year(df).collect()[0]

  assert row["year"] == 2025