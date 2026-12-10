from unittest.mock import patch

from resume_agent.storage import memory as memory_mod


def test_memory(tmp_path):
    test_file = tmp_path / "test_memory.json"

    with patch.object(memory_mod, "MEMORY_FILE", str(test_file)):
        from resume_agent.storage.memory import load_memory, save_memory

        save_memory({"a": 1, "b": 2})
        assert load_memory() == {"a": 1, "b": 2}

    assert test_file.exists()
