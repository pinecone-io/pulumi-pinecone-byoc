import pytest

from pulumi_pinecone_byoc.aws.bucket_emptier import PAGE_SIZE, empty_bucket


class FakeS3:
    """A versioned bucket whose list ignores markers, as `empty_bucket` never sends one."""

    def __init__(self, versions: int, markers: int, fail_keys: frozenset[str] = frozenset()):
        self.objects = [("v", f"log,{i},{i + 1},abc,1048576", f"v{i}") for i in range(versions)]
        self.objects += [("m", f"log,{i},{i + 1},def,1048576", f"m{i}") for i in range(markers)]
        self.fail_keys = fail_keys
        self.lists = 0

    def list_object_versions(self, Bucket: str, MaxKeys: int, **kwargs):
        assert not kwargs, "empty_bucket must not page with markers or an encoding type"
        self.lists += 1
        page = self.objects[:MaxKeys]
        return {
            "Versions": [{"Key": k, "VersionId": v} for kind, k, v in page if kind == "v"],
            "DeleteMarkers": [{"Key": k, "VersionId": v} for kind, k, v in page if kind == "m"],
        }

    def delete_objects(self, Bucket: str, Delete: dict):
        gone = {(o["Key"], o["VersionId"]) for o in Delete["Objects"]}
        errors = [{"Key": k, "Code": "AccessDenied"} for k, _ in gone if k in self.fail_keys]
        self.objects = [
            o for o in self.objects if (o[1], o[2]) not in gone or o[1] in self.fail_keys
        ]
        return {"Errors": errors} if errors else {}


def test_every_version_and_delete_marker_is_deleted_whatever_the_keys_hold():
    s3 = FakeS3(versions=2 * PAGE_SIZE + 7, markers=PAGE_SIZE + 3)

    assert empty_bucket(s3, "b") == 3 * PAGE_SIZE + 10
    assert s3.objects == []


def test_an_empty_bucket_takes_one_list_and_no_deletes():
    s3 = FakeS3(versions=0, markers=0)

    assert empty_bucket(s3, "b") == 0
    assert s3.lists == 1


def test_an_object_s3_refuses_to_delete_stops_it_rather_than_looping():
    s3 = FakeS3(versions=3, markers=0, fail_keys=frozenset({"log,1,2,abc,1048576"}))

    with pytest.raises(RuntimeError, match="1 objects not deleted"):
        empty_bucket(s3, "b")
