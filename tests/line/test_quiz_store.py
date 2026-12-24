import logging
from concurrent import futures

import grpc
import pytest
from google.cloud.datastore_v1.types import datastore as api
from google.cloud.datastore_v1.types import entity as entity_types
from google.cloud.datastore_v1.types import query as query_types

from line.quiz_store import DatastoreQuizStore


# Test input/behavior overview:
# The real google-cloud-datastore client talks to an in-process gRPC server, so
# an incompatible protobuf/grpcio build fails here instead of in production.
# - save then read -> same values, previous word is returned on overwrite
# - list -> only the items of the given user
# - delete -> the item is gone


class FakeDatastore(grpc.GenericRpcHandler):
    def __init__(self):
        self.entities = {}
        self.methods = {
            "Lookup": (self.lookup, api.LookupRequest),
            "Commit": (self.commit, api.CommitRequest),
            "RunQuery": (self.run_query, api.RunQueryRequest),
        }

    def service(self, details):
        method = self.methods.get(details.method.rsplit("/", 1)[-1])
        if method is None:
            return None
        handler, request_type = method
        return grpc.unary_unary_rpc_method_handler(
            lambda request, context: handler(request),
            request_deserializer=request_type.deserialize,
            response_serializer=lambda response: type(response).serialize(response),
        )

    @staticmethod
    def _name(key):
        return key.path[-1].name

    def lookup(self, request):
        response = api.LookupResponse()
        for key in request.keys:
            entity = self.entities.get(self._name(key))
            if entity is None:
                missing = query_types.EntityResult(entity=entity_types.Entity(key=key))
                response.missing.append(missing)
            else:
                response.found.append(query_types.EntityResult(entity=entity))
        return response

    def commit(self, request):
        results = []
        for mutation in request.mutations:
            if "delete" in mutation:
                self.entities.pop(self._name(mutation.delete), None)
            else:
                self.entities[self._name(mutation.upsert.key)] = mutation.upsert
            results.append(api.MutationResult(version=1))
        return api.CommitResponse(mutation_results=results)

    def run_query(self, request):
        condition = request.query.filter.property_filter
        if not condition.property.name:
            condition = request.query.filter.composite_filter.filters[0].property_filter
        name, value = condition.property.name, condition.value.string_value
        found = [
            query_types.EntityResult(entity=entity)
            for entity in self.entities.values()
            if entity.properties[name].string_value == value
        ]
        return api.RunQueryResponse(
            batch=query_types.QueryResultBatch(
                entity_result_type=query_types.EntityResult.ResultType.FULL,
                entity_results=found,
                more_results=query_types.QueryResultBatch.MoreResultsType.NO_MORE_RESULTS,
            )
        )


@pytest.fixture
def store(monkeypatch):
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    server.add_generic_rpc_handlers((FakeDatastore(),))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    monkeypatch.setenv("DATASTORE_EMULATOR_HOST", f"127.0.0.1:{port}")
    yield DatastoreQuizStore("test-project", logging.getLogger(__name__))
    server.stop(None)


def test_datastore_saved_quiz_is_read_back(store):
    assert store.set_word("user-a", 1, "漢字", "union", "問題", "解答") == ""
    assert store.get_quiz_item("user-a", 1) == {
        "word": "漢字",
        "quiz_mode": "union",
        "quiz_prompt": "問題",
        "quiz_answer": "解答",
    }


def test_datastore_overwrite_returns_previous_word(store):
    store.set_word("user-a", 1, "漢字")
    assert store.set_word("user-a", 1, "熟語") == "漢字"
    assert store.get_word("user-a", 1) == "熟語"


def test_datastore_list_returns_only_the_users_items(store):
    store.set_word("user-a", 1, "漢字")
    store.set_word("user-a", 2, "熟語")
    store.set_word("user-b", 1, "合成")
    assert store.list_words("user-a") == {1: "漢字", 2: "熟語"}
    assert set(store.list_quiz_items("user-b")) == {1}


def test_datastore_deleted_quiz_is_gone(store):
    store.set_word("user-a", 1, "漢字")
    store.delete_word("user-a", 1)
    assert store.get_quiz_item("user-a", 1) == {}
