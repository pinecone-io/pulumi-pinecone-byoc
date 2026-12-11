"""The AWS provider's own force_destroy lists versions with `EncodingType=url` and hands the
still-encoded `NextKeyMarker` back as the next `KeyMarker`. Once a page ends on a key the
encoding changes, such as FDB backup logs (`log,<begin>,<end>,...`), S3 returns that page
forever and the bucket is never deleted. This lists without a marker at all: each pass
deletes what it got, so the next pass starts over from the beginning.
"""

from typing import Any

import boto3
import pulumi
from pulumi.dynamic import CreateResult, Resource, ResourceProvider

PAGE_SIZE = 1000


def empty_bucket(s3: Any, bucket: str) -> int:
    deleted = 0
    while True:
        page = s3.list_object_versions(Bucket=bucket, MaxKeys=PAGE_SIZE)
        objects = [
            {"Key": v["Key"], "VersionId": v["VersionId"]}
            for v in page.get("Versions", []) + page.get("DeleteMarkers", [])
        ][:PAGE_SIZE]
        if not objects:
            return deleted
        response = s3.delete_objects(Bucket=bucket, Delete={"Objects": objects, "Quiet": True})
        if errors := response.get("Errors"):
            raise RuntimeError(
                f"emptying {bucket}: {len(errors)} objects not deleted, e.g. {errors[0]}"
            )
        deleted += len(objects)


class _BucketEmptierProvider(ResourceProvider):
    def create(self, props: dict[str, Any]) -> CreateResult:
        return CreateResult(id_=props["bucket"], outs=props)

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        s3 = boto3.client("s3", region_name=_props["region"])
        try:
            deleted = empty_bucket(s3, _props["bucket"])
        except s3.exceptions.NoSuchBucket:
            return
        pulumi.log.info(f"emptied {_props['bucket']}: {deleted} versions and delete markers")


class BucketEmptier(Resource):
    """Deleted before the bucket it depends on, so the bucket is empty by the time the
    provider deletes it."""

    def __init__(
        self,
        name: str,
        bucket: pulumi.Input[str],
        region: str,
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__(_BucketEmptierProvider(), name, {"bucket": bucket, "region": region}, opts)
