# 참고 자료 및 실험 설계 매핑

확인: 2026-12-23 KST. 공식 문서의 최신 계약 기준; 실제 모델 지원 여부는 별도 live smoke에서 점검.

## Context Engineering 관련 공개 자료

- 실험 설계의 출발점: 도구 정의의 지연 로딩, 대용량 관측 결과의 별도 보존, 필요한 컨텍스트의 선택적 노출을 비교할 때 정확도뿐 아니라 전체 실행 토큰·추가 호출·지연을 함께 측정한다.
- [Cursor — Dynamic Context Discovery](https://cursor.com/blog/dynamic-context-discovery). 이전 transcript의 별도 보존과 필요한 구간 검색, 필요한 도구 정의 지연 로딩. MCP 도구를 호출한 해당 A/B 실행에서 총 agent tokens 46.9% 감소를 보고했으나 도구 수에 따른 편차가 큼. 이 숫자를 본 PoC의 예상 결과나 목표로 사용하지 않았다.
- [LangChain — Context Engineering Starts with Retrieval](https://www.langchain.com/blog/context-engineering-starts-with-retrieval). 검색·필요 정보 선택과 오래된 정보/노이즈 제거의 중요성. 이 실험은 retrieval 알고리즘 자체가 아니라 동일한 입력으로부터 무엇을 노출하는지 검증한다.
- [LangChain — RAG with Deep Agents](https://docs.langchain.com/oss/python/deepagents/rag). 추가 참고 링크; 본 구현에서 Deep Agents를 의존성으로 사용하지 않았다.

## 공식 API 계약 (OpenAI)

| 자료 | 본 실험에 반영한 내용 |
|---|---|
| [Chat completion reference](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) | messages, role developer/system/user/assistant/tool, max_completion_tokens, prompt_tokens_details.cached_tokens |
| [Responses create reference](https://developers.openai.com/api/reference/resources/responses/methods/create) / [Python reference](https://developers.openai.com/api/reference/python/resources/responses/methods/create) | input array, instructions, previous_response_id, store, truncation, max_output_tokens, input/output usage. Responses output text는 raw output item에서 추출 |
| [Conversation state](https://developers.openai.com/api/docs/guides/conversation-state?api-mode=responses) | 기본 stateless replay와 server-side chaining 분리. 초기 developer guidance는 chain에 남고 top-level instructions는 요청 단위. 이전 입력도 과금됨 |
| [Text generation](https://developers.openai.com/api/docs/guides/text) | 재사용 정책은 초기 developer item, 요청별 안내는 instructions. 역할 권한 및 GPT-6.2 이후 instructions billing 차이 |
| [Migrate to Responses](https://developers.openai.com/api/docs/guides/migrate-to-responses) | messages vs typed items, function_call + function_call_output ID 계약 |
| [Function calling](https://developers.openai.com/api/docs/guides/function-calling) | 반환된 tool call에 대응하는 결과 ID, tool_choice none |
| [Prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching) | 일치 prefix, usage field, GPT-5.6+ explicit/implicit mode, breakpoint, 새 모델의 자동 cache 경계 함정; 동일 요청의 cached input을 total input에 중복 집계하지 않음 |

OpenAI 최신 reasoning 모델은 developer role을 권고한다. system arm은 역사적/모델별 차이를 관측하기 위한 실험이며 둘을 서로 다른 권한 등급으로 가정하지 않는다. 일부 모델에는 role 차이가 없거나 하나가 거부될 수 있다.

## 공식 API 계약 (Anthropic)

| 자료 | 본 실험에 반영한 내용 |
|---|---|
| [Create a Message](https://platform.claude.com/docs/en/api/messages/create) | top-level system, messages user/assistant, max_tokens, anthropic-version, usage |
| [Using Messages](https://platform.claude.com/docs/en/build-with-claude/working-with-messages) | 기본적으로 stateless; full history를 보내는 방식. 일부 최신 모델은 중간 system 메시지를 지원하나 portable adapter는 top-level system만 사용, assistant prefill 미사용 |
| [Prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) | cache_control ephemeral, 별도 cache_creation_input_tokens 및 cache_read_input_tokens, minimum length 모델별 차이 |
| [How tool use works](https://platform.claude.com/docs/en/agents-and-tools/tool-use/how-tool-use-works) / [Handle tool calls](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls) | tool_use assistant block → 즉시 tool_result user 블록(다른 텍스트보다 앞). tool_choice none으로 후속 tool 호출 비활성 |
| [Define tools](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools) | tools schema와 tool_choice 계약 |

일부 Claude 모델의 mid-conversation system role과 beta stateful message threads는 이번 portability/quality 비교에서 제외했다. 해당 모델/버전의 별도 capability test에서 확장한다. 문서에 등장하는 provider 기능을 모두 구현한 것은 아니며 이 PoC의 목적은 위 실험 축이다.
