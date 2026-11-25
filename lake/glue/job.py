import sys

from awsglue.context import GlueContext
from awsglue.job import Job
from awsglue.utils import getResolvedOptions
from pyspark.context import SparkContext
from pyspark.sql import functions as F

from transform import add_lineage, add_year, clean_energy_prices

args = getResolvedOptions(sys.argv, ["JOB_NAME", "source_path", "target_path"])

sc = SparkContext.getOrCreate()
glue_context = GlueContext(sc)
spark = glue_context.spark_session
job = Job(glue_context)
job.init(args["JOB_NAME"], args)

spark.conf.set("spark.sql.session.timeZone", "UTC")
spark.conf.set("spark.sql.sources.partitionOverwriteMode", "dynamic")

raw = (
  spark.read
  .option("header", True)
  .option("sep", "\t")
  .csv(args["source_path"])
  .withColumn("source_file", F.input_file_name())
)

prices = add_year(clean_energy_prices(add_lineage(raw)))

(
  prices.repartition("year")
  .write
  .mode("overwrite")
  .partitionBy("year")
  .parquet(args["target_path"])
)

job.commit()