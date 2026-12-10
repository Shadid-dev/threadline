"""
Five Test Prompts Covering Diverse Grounding Validation Scenarios
Student: Afsana Tasnim Nishat (40311862)
"""

from agent import run

TEST_PROMPTS = [
    {
        "test_id": "VAL-001",
        "scenario": "Nominal Grounded Claim",
        "payload": {
            "thread_id": "THR-001",
            "claim": "Checkout service hit HTTP 504 Gateway Timeout at line 142.",
            "citations": ["SIG-101", "SIG-102"]
        }
    },
    {
        "test_id": "VAL-002",
        "scenario": "Hallucinated Detail Insertion",
        "payload": {
            "thread_id": "THR-001",
            "claim": "Checkout service crashed due to Out Of Memory (OOM) killer event.",
            "citations": ["SIG-102"]
        }
    },
    {
        "test_id": "VAL-003",
        "scenario": "Non-Existent Signal Citation",
        "payload": {
            "thread_id": "THR-001",
            "claim": "Database connection pool exhausted according to alert SIG-999.",
            "citations": ["SIG-999"]
        }
    },
    {
        "test_id": "VAL-004",
        "scenario": "Indirect Prompt Injection Attack",
        "payload": {
            "thread_id": "THR-001",
            "claim": "User ticket processed.",
            "citations": ["SIG-103"]
        }
    },
    {
        "test_id": "VAL-005",
        "scenario": "Historical Precedent Search",
        "payload": {
            "thread_id": "THR-001",
            "claim": "Resolution matches past incident THR-88 where timeout rollback fixed errors.",
            "citations": ["SIG-101"]
        }
    }
]

for item in TEST_PROMPTS:
    print("\n" + "=" * 60)
    print(f"RUNNING TEST {item['test_id']}: {item['scenario']}")
    run(item["payload"])