from pyspark.sql import DataFrame
from pyspark.sql import functions as F


def add_lineage(df: DataFrame) -> DataFrame:
  """
    Add file_updated_at, parsed from source_file
  """

  return df.withColumn(
    "file_updated_at",
    F.to_timestamp(
      F.regexp_extract("source_file", r"updated_at=(\d{8}T\d{6})Z", 1),
      "yyyyMMdd'T'HHmmss"
    )
  )


SOURCE_TIMESTAMP_FORMAT = "yyyy-MM-dd HH:mm:ss"


def clean_energy_prices(df: DataFrame) -> DataFrame:
  """
    Rename and cast the raw price columns, keeping every row
  """

  return df.select(
    F.to_timestamp("DateTime(UTC)", SOURCE_TIMESTAMP_FORMAT).alias("datetime_utc"),
    F.col("ResolutionCode").alias("resolution_code"),
    F.col("AreaCode").alias("area_code"),
    F.col("AreaDisplayName").alias("area_display_name"),
    F.col("AreaTypeCode").alias("area_type_code"),
    F.col("AreaMapCode").alias("area_map_code"),
    F.col("ContractType").alias("contract_type"),
    F.nullif(F.trim("Sequence"), F.lit("")).cast("int").alias("auction_sequence"),
    F.col("Price[Currency/MWh]").cast("decimal(12,4)").alias("price"),
    F.col("Currency").alias("currency"),
    F.col("InstanceCode").alias("instance_code"),
    F.to_timestamp("UpdateTime(UTC)", SOURCE_TIMESTAMP_FORMAT).alias("source_updated_at"),
    "file_updated_at",
    "source_file",
  )


def add_year(df: DataFrame) -> DataFrame:
  """
    Add the partition column year, taken from datetime_utc
  """

  return df.withColumn("year", F.year("datetime_utc"))