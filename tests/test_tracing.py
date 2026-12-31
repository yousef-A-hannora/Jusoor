import os
import subprocess
import sys
import textwrap


def test_disabled_tracing_does_not_import_or_export_langfuse():
    script = textwrap.dedent(
        """
        import sys
        import asyncio
        import os
        from types import SimpleNamespace
        from shared.tracing import AsyncOpenAI, langfuse_prompt_kwargs, trace_metadata, tracing_enabled
        from openai import AsyncOpenAI as PlainAsyncOpenAI
        from shared import llm

        assert not tracing_enabled()
        assert AsyncOpenAI is PlainAsyncOpenAI
        assert trace_metadata() is None
        assert langfuse_prompt_kwargs(object()) == {}
        assert not any(name == 'langfuse.openai' or name.startswith('langfuse.openai.') for name in sys.modules)

        captured = {}
        class Completions:
            async def create(self, **kwargs):
                captured.update(kwargs)
                return SimpleNamespace(choices=[SimpleNamespace(finish_reason='stop', message=SimpleNamespace(content='{}'))])
        client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
        llm._client_for = lambda *args: client
        os.environ['OPENROUTER_API_KEY'] = 'test-key'
        asyncio.run(llm.ask_json('system', {}, langfuse_prompt=object()))
        assert not {'name', 'metadata', 'langfuse_prompt'} & captured.keys()
        """
    )
    env = os.environ.copy()
    for disabled_value in ("0", "false", "no", "off"):
        env.update(
            LANGFUSE_TRACING_ENABLED=disabled_value,
            LANGFUSE_PUBLIC_KEY="test-public",
            LANGFUSE_SECRET_KEY="test-secret",
        )
        subprocess.run([sys.executable, "-c", script], check=True, env=env)
