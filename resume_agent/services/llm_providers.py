"""
LLM provider implementations for different services (Ollama, Groq, OpenAI).
"""

import json
import time
import requests
from typing import Optional, List, Dict, Any
from abc import ABC, abstractmethod
from langchain_core.messages import BaseMessage

from ..utils.logger import logger
from ..utils.exceptions import LLMError


class LLMProvider(ABC):
    """Abstract base class for LLM providers"""

    @abstractmethod
    def invoke(self, messages: List[BaseMessage], tier: Optional[str] = None) -> str:
        """Invoke the LLM with messages and return response.

        `tier` names the intended cost/capability band ("simple", "standard",
        "complex"). Providers pinned to one model ignore it; only the routing
        provider acts on it.
        """
        pass

    def resolve_tier_model(self, tier: Optional[str]) -> Optional[str]:
        """Model this provider would use for `tier`, or None when it cannot route."""
        return None
    
    @abstractmethod
    def get_model_name(self) -> str:
        """Get the model name being used"""
        pass


class OllamaProvider(LLMProvider):
    """Ollama local LLM provider"""
    
    def __init__(self, model_name: str):
        try:
            from langchain_ollama import OllamaLLM
            self.model_name = model_name
            self.model = OllamaLLM(model=model_name)
            logger.info(f"Initialized Ollama provider with model: {model_name}")
        except ImportError:
            raise LLMError(
                "langchain-ollama not installed",
                provider="ollama",
                fix_instructions="Install with: pip install langchain-ollama"
            )
    
    def invoke(self, messages: List[BaseMessage], tier: Optional[str] = None) -> str:
        """Invoke Ollama LLM"""
        try:
            response = self.model.invoke(messages)
            return response.strip() if hasattr(response, 'strip') else str(response).strip()
        except Exception as e:
            raise LLMError(
                f"Ollama invocation failed: {e}",
                provider="ollama"
            )
    
    def get_model_name(self) -> str:
        return self.model_name


class GroqProvider(LLMProvider):
    """Groq API provider"""
    
    def __init__(self, api_key: str, model_name: str = "llama-3.3-70b-versatile", 
                 temperature: float = 0.3, top_p: float = 0.9, max_tokens: int = 4000):
        if not api_key:
            raise LLMError(
                "GROQ_API_KEY is required for Groq provider",
                provider="groq",
                fix_instructions=(
                    "1. Get your Groq API key from: https://console.groq.com\n"
                    "2. Add to .env file: GROQ_API_KEY=your_key_here\n"
                    "3. Set provider: LLM_PROVIDER=groq"
                )
            )
        
        self.api_key = api_key
        self.model_name = model_name
        self.temperature = temperature
        self.top_p = top_p
        self.max_tokens = max_tokens
        self.base_url = "https://api.groq.com/openai/v1/chat/completions"
        logger.info(f"Initialized Groq provider with model: {model_name}")
    
    def _messages_to_dict(self, messages: List[BaseMessage]) -> List[Dict[str, str]]:
        """Convert LangChain messages to Groq API format"""
        result = []
        for msg in messages:
            role = "system" if msg.__class__.__name__ == "SystemMessage" else "user"
            content = str(msg.content)
            result.append({"role": role, "content": content})
        return result
    
    def invoke(self, messages: List[BaseMessage], tier: Optional[str] = None) -> str:
        """Invoke Groq API"""
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }
        
        payload = {
            "model": self.model_name,
            "messages": self._messages_to_dict(messages),
            "temperature": self.temperature,
            "top_p": self.top_p,
            "max_tokens": self.max_tokens,
            "stream": False
        }
        
        # Retry logic for transient errors
        from ..config import settings
        from ..utils.logger import logger
        timeout = settings.google_api_timeout  # Reuse timeout setting
        
        max_retries = 3
        for attempt in range(max_retries):
            try:
                logger.info("Calling Groq API", model=self.model_name, attempt=attempt+1, max_retries=max_retries)
                response = requests.post(
                    self.base_url,
                    headers=headers,
                    json=payload,
                    timeout=timeout
                )
                
                if response.ok:
                    data = response.json()
                    content = data["choices"][0]["message"]["content"]
                    logger.info("Groq API call successful", response_length=len(content) if content else 0)
                    return content.strip() if content else ""
                
                # Handle rate limiting and server errors
                if response.status_code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                    wait_time = 1.5 * (attempt + 1)
                    logger.warning(f"Groq API error {response.status_code}, retrying in {wait_time}s")
                    time.sleep(wait_time)
                    continue
                
                error_msg = response.text[:300] if response.text else "Unknown error"
                raise LLMError(
                    f"Groq API error {response.status_code}: {error_msg}",
                    provider="groq"
                )
                
            except requests.exceptions.RequestException as e:
                if attempt < max_retries - 1:
                    wait_time = 1.5 * (attempt + 1)
                    logger.warning(f"Groq request failed, retrying in {wait_time}s: {e}")
                    time.sleep(wait_time)
                    continue
                raise LLMError(
                    f"Groq API request failed: {e}",
                    provider="groq"
                )
        
        raise LLMError(
            f"Groq API failed after {max_retries} attempts",
            provider="groq"
        )
    
    def get_model_name(self) -> str:
        return self.model_name


class OpenAIProvider(LLMProvider):
    """OpenAI API provider"""
    
    def __init__(self, api_key: str, model_name: str = "gpt-4o-mini",
                 temperature: float = 0.3, top_p: float = 0.9, max_tokens: int = 4000):
        if not api_key:
            raise LLMError(
                "OPENAI_API_KEY is required for OpenAI provider",
                provider="openai",
                fix_instructions=(
                    "1. Get your OpenAI API key from: https://platform.openai.com/api-keys\n"
                    "2. Add to .env file: OPENAI_API_KEY=your_key_here\n"
                    "3. Set provider: LLM_PROVIDER=openai"
                )
            )
        
        self.api_key = api_key
        self.model_name = model_name
        self.temperature = temperature
        self.top_p = top_p
        self.max_tokens = max_tokens
        self.base_url = "https://api.openai.com/v1/chat/completions"
        logger.info(f"Initialized OpenAI provider with model: {model_name}")
    
    def _messages_to_dict(self, messages: List[BaseMessage]) -> List[Dict[str, str]]:
        """Convert LangChain messages to OpenAI API format"""
        result = []
        for msg in messages:
            role = "system" if msg.__class__.__name__ == "SystemMessage" else "user"
            content = str(msg.content)
            result.append({"role": role, "content": content})
        return result
    
    def invoke(self, messages: List[BaseMessage], tier: Optional[str] = None) -> str:
        """Invoke OpenAI API"""
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }
        
        payload = {
            "model": self.model_name,
            "messages": self._messages_to_dict(messages),
            "temperature": self.temperature,
            "top_p": self.top_p,
            "max_tokens": self.max_tokens
        }
        
        # Retry logic
        from ..config import settings
        timeout = settings.google_api_timeout  # Reuse timeout setting
        
        max_retries = 3
        for attempt in range(max_retries):
            try:
                response = requests.post(
                    self.base_url,
                    headers=headers,
                    json=payload,
                    timeout=timeout
                )
                
                if response.ok:
                    data = response.json()
                    content = data["choices"][0]["message"]["content"]
                    return content.strip() if content else ""
                
                if response.status_code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                    wait_time = 1.5 * (attempt + 1)
                    logger.warning(f"OpenAI API error {response.status_code}, retrying in {wait_time}s")
                    time.sleep(wait_time)
                    continue
                
                error_msg = response.text[:300] if response.text else "Unknown error"
                raise LLMError(
                    f"OpenAI API error {response.status_code}: {error_msg}",
                    provider="openai"
                )
                
            except requests.exceptions.RequestException as e:
                if attempt < max_retries - 1:
                    wait_time = 1.5 * (attempt + 1)
                    logger.warning(f"OpenAI request failed, retrying in {wait_time}s: {e}")
                    time.sleep(wait_time)
                    continue
                raise LLMError(
                    f"OpenAI API request failed: {e}",
                    provider="openai"
                )
        
        raise LLMError(
            f"OpenAI API failed after {max_retries} attempts",
            provider="openai"
        )
    
    def get_model_name(self) -> str:
        return self.model_name


class AnthropicProvider(LLMProvider):
    """Anthropic Claude API provider"""

    def __init__(
        self,
        api_key: str,
        model_name: str = "claude-sonnet-4-6",
        temperature: float = 0.3,
        max_tokens: int = 4096,
    ):
        if not api_key:
            raise LLMError(
                "ANTHROPIC_API_KEY is required for Anthropic provider",
                provider="anthropic",
                fix_instructions=(
                    "1. Get your API key from: https://console.anthropic.com\n"
                    "2. Add to .env: ANTHROPIC_API_KEY=your_key_here\n"
                    "3. Set LLM_PROVIDER=anthropic"
                ),
            )
        try:
            import anthropic
            self._client = anthropic.Anthropic(api_key=api_key)
        except ImportError:
            raise LLMError(
                "anthropic package not installed",
                provider="anthropic",
                fix_instructions="Install with: pip install anthropic",
            )
        self.api_key = api_key
        self.model_name = model_name
        self.temperature = temperature
        self.max_tokens = max_tokens
        logger.info(f"Initialized Anthropic provider with model: {model_name}")

    def _messages_to_anthropic(self, messages: List[BaseMessage]):
        """Convert LangChain messages to Anthropic format: system string + messages list (user/assistant only)."""
        system_parts = []
        api_messages = []
        for msg in messages:
            name = msg.__class__.__name__
            content = str(msg.content) if hasattr(msg, "content") else ""
            content = content.strip()
            if not content:
                continue
            if name == "SystemMessage":
                system_parts.append(content)
            else:
                role = "user" if name == "HumanMessage" else "assistant"
                api_messages.append({"role": role, "content": content})
        system = "\n\n".join(system_parts) if system_parts else None
        return system, api_messages

    def invoke(self, messages: List[BaseMessage], tier: Optional[str] = None) -> str:
        """Invoke Anthropic Messages API."""
        system, api_messages = self._messages_to_anthropic(messages)
        if not api_messages:
            raise LLMError("At least one user or assistant message required", provider="anthropic")
        kwargs = {
            "model": self.model_name,
            "max_tokens": self.max_tokens,
            "messages": api_messages,
            "temperature": self.temperature,
        }
        if system:
            kwargs["system"] = system
        try:
            response = self._client.messages.create(**kwargs)
            if response.content and len(response.content) > 0:
                block = response.content[0]
                text = block.text if hasattr(block, "text") else str(block)
                return text.strip()
            return ""
        except Exception as e:
            raise LLMError(
                f"Anthropic API failed: {e}",
                provider="anthropic",
            )

    def get_model_name(self) -> str:
        return self.model_name


# Rejects any non-default temperature, thinks unless told not to, and counts
# about 30% more tokens for the same text than Haiku 4.5.
_HAIKU_5_5 = "claude-haiku-5-5"


class TautProvider(LLMProvider):
    """taut middleware as an in-process provider.

    taut sits in front of the real provider and adds two things this app lacks:
    a heuristic that routes each call to a model tier (the extraction agents are
    mechanical and do not need the tailoring model), and per-call token/cost
    accounting, which nothing here records today. Its own semantic cache is left
    off because LLMService and AgentCache already cache on an exact hash.

    Runs as a library, not the `taut serve` proxy — `Pipeline.run_sync` handles
    the sync/async boundary, so no extra process to deploy.
    """

    def __init__(
        self,
        api_key: str,
        default_model: str,
        tiers: Optional[Dict[str, List[str]]] = None,
        routing_enabled: bool = True,
        temperature: float = 0.3,
        max_tokens: int = 4096,
        timeout: float = 60.0,
    ):
        if not api_key:
            raise LLMError(
                "An upstream API key is required for the taut provider",
                provider="taut",
                fix_instructions=(
                    "1. Add the upstream key to .env (e.g. ANTHROPIC_API_KEY=...)\n"
                    "2. Set LLM_PROVIDER=taut\n"
                    "3. Set TAUT_DEFAULT_MODEL to a litellm model id, e.g. "
                    "anthropic/claude-sonnet-4-6"
                ),
            )
        try:
            from taut import PrefixAlignmentConfig, TautConfig, TieredRoutingConfig, create_pipeline
        except ImportError:
            raise LLMError(
                "taut package not installed",
                provider="taut",
                fix_instructions="Install with: pip install taut",
            )

        self.default_model = default_model
        self.model_name = default_model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.routing_enabled = routing_enabled
        self.tiers = tiers or {}
        self.last_usage: Dict[str, Any] = {}

        config = TautConfig(
            api_key=api_key,
            default_model=default_model,
            timeout=timeout,
            # Off: LLMService already caches responses on an exact hash, and the
            # JSON crusher only fires on a whole-message JSON payload, which none
            # of this app's prompts are.
            cache=None,
            compression=None,
            # On: harmless for the current single-turn prompts, and it stamps
            # Anthropic cache_control once a prompt leads with a stable system
            # block of 1024+ tokens.
            prefix=PrefixAlignmentConfig(),
            routing=(
                TieredRoutingConfig(tiers=tiers) if routing_enabled and tiers else None
            ),
            restraint=None,
            guard=None,
        )
        self._pipeline = create_pipeline(config)
        logger.info(
            "Initialized taut provider",
            default_model=default_model,
            routing_enabled=bool(routing_enabled and tiers),
            tiers=tiers or {},
        )

    def _to_taut_messages(self, messages: List[BaseMessage]):
        """Map LangChain messages onto taut's role/content messages."""
        from taut import Message

        role_map = {"SystemMessage": "system", "AIMessage": "assistant"}
        converted = []
        for msg in messages:
            content = str(getattr(msg, "content", "")).strip()
            if not content:
                continue
            role = role_map.get(msg.__class__.__name__, "user")
            converted.append(Message(role=role, content=content))
        return converted

    def resolve_tier_model(self, tier: Optional[str]) -> Optional[str]:
        """Map a caller-declared tier onto a configured model id.

        Returns None when the caller named no tier (or an unconfigured one), which
        is the signal to fall back to taut's own classifier.
        """
        if not tier:
            return None
        models = self.tiers.get(tier) or []
        return models[0] if models else None

    def _request_settings(self, routed_model: Optional[str]) -> Dict[str, Any]:
        """Sampling, thinking and length settings the chosen model accepts.

        With no model chosen yet, taut may pick any configured tier, so the
        settings must suit all of them.
        """
        candidates = (
            [routed_model]
            if routed_model
            else [model for models in self.tiers.values() for model in models]
        )
        if not any(_HAIKU_5_5 in model for model in candidates):
            return {"temperature": self.temperature, "max_tokens": self.max_tokens}

        settings: Dict[str, Any] = {"max_tokens": self.max_tokens * 4 // 3}
        # Thinking counts toward max_tokens and could cut off a parsed resume.
        # Other vendors' models do not accept the parameter.
        if all("claude" in model for model in candidates):
            settings["metadata"] = {"openai_params": {"thinking": {"type": "disabled"}}}
        return settings

    def invoke(self, messages: List[BaseMessage], tier: Optional[str] = None) -> str:
        from taut import LLMRequest

        taut_messages = self._to_taut_messages(messages)
        if not taut_messages:
            raise LLMError("At least one non-empty message is required", provider="taut")

        # A caller-declared tier wins. taut's classifier scores on length and
        # keyword hits, and the length factor saturates at 0.3 -- the same value
        # as the "simple" threshold. That put the revision and fit calls on the
        # cheap tier by accident, so the call sites that care now say so.
        # ignore_client_model is false, so an explicit model short-circuits
        # classification rather than being reclassified.
        routed_model = self.resolve_tier_model(tier)
        if routed_model is None and not (self.routing_enabled and self.tiers):
            routed_model = self.default_model

        request = LLMRequest(
            messages=taut_messages,
            # Left unset only when no tier was declared and routing is on: that
            # is what lets the classifier pick.
            model=routed_model,
            **self._request_settings(routed_model),
        )
        try:
            response = self._pipeline.run_sync(request)
        except Exception as e:
            raise LLMError(f"taut pipeline failed: {e}", provider="taut")

        usage = response.usage
        self.last_usage = {
            # Named apart from the configured model: routing may have picked a
            # different tier for this call.
            "routed_model": response.model,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cached_tokens": usage.cached_tokens or 0,
            "cost_usd": response.cost_usd,
        }
        logger.info(
            "taut call complete",
            model=response.model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=usage.cached_tokens or 0,
            cost_usd=response.cost_usd,
        )
        return (response.content or "").strip()

    def get_model_name(self) -> str:
        return self.model_name


def create_provider(provider_type: str, **kwargs) -> LLMProvider:
    """
    Factory function to create LLM provider instances.

    Args:
        provider_type: One of "ollama", "groq", "openai", "anthropic", or "taut"
        **kwargs: Provider-specific configuration

    Returns:
        LLMProvider instance
    """
    provider_type = provider_type.lower().strip()

    if provider_type == "ollama":
        model_name = kwargs.get("model_name", "llama2")
        return OllamaProvider(model_name=model_name)
    
    elif provider_type == "groq":
        api_key = kwargs.get("api_key")
        model_name = kwargs.get("model_name", "llama-3.3-70b-versatile")
        temperature = kwargs.get("temperature", 0.3)
        top_p = kwargs.get("top_p", 0.9)
        max_tokens = kwargs.get("max_tokens", 4000)
        return GroqProvider(
            api_key=api_key,
            model_name=model_name,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens
        )
    
    elif provider_type == "openai":
        api_key = kwargs.get("api_key")
        model_name = kwargs.get("model_name", "gpt-4o-mini")
        temperature = kwargs.get("temperature", 0.3)
        top_p = kwargs.get("top_p", 0.9)
        max_tokens = kwargs.get("max_tokens", 4000)
        return OpenAIProvider(
            api_key=api_key,
            model_name=model_name,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens
        )

    elif provider_type == "anthropic":
        api_key = kwargs.get("api_key")
        model_name = kwargs.get("model_name", "claude-sonnet-4-6")
        temperature = kwargs.get("temperature", 0.3)
        max_tokens = kwargs.get("max_tokens", 4096)
        return AnthropicProvider(
            api_key=api_key,
            model_name=model_name,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    elif provider_type == "taut":
        return TautProvider(
            api_key=kwargs.get("api_key"),
            default_model=kwargs.get("default_model", "anthropic/claude-sonnet-4-6"),
            tiers=kwargs.get("tiers"),
            routing_enabled=kwargs.get("routing_enabled", True),
            temperature=kwargs.get("temperature", 0.3),
            max_tokens=kwargs.get("max_tokens", 4096),
            timeout=kwargs.get("timeout", 60.0),
        )

    else:
        from ..utils.exceptions import ConfigError
        raise ConfigError(
            f"Unknown LLM provider: {provider_type}",
            config_key="LLM_PROVIDER",
            fix_instructions=(
                f"1. Set LLM_PROVIDER to one of: ollama, groq, openai, anthropic, taut\n"
                f"2. Current value: {provider_type}\n"
                f"3. Update your .env file with: LLM_PROVIDER=anthropic (or groq/ollama/openai/taut)"
            )
        )
