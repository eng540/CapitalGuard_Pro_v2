# Isolated repro for F-29: pure ProviderRouter state logic, no network, no real keys.
import sys, os
sys.path.insert(0, os.path.expanduser('~/cg/ai_service'))
from services.provider_router import ProviderRouter, ProviderRoute
r = ProviderRoute('openrouter','m1','https://openrouter.ai/x','k')
router = ProviderRouter([r])
print('routes before:', len(router.routes_for('text')))
for i in range(3): router.record_failure(r, 200)   # 3 unusable (non-signal) replies, as llm_parser does
print('after 3 x status-200 failures:', len(router.routes_for('text')))
router2 = ProviderRouter([r]); router2.record_failure(r, 422)
print('after 1 x 422:', len(router2.routes_for('text')), 'cooldown', router2.permanent_cooldown_seconds)

# Level 2: real llm_parser._parse_with_configured_routes with the HTTP call mocked (no network).
import asyncio, json
os.environ['AI_MODEL_ROUTES']=json.dumps([{"provider":"openrouter","model":"m1","api_url":"https://openrouter.ai/api","api_key_env":"FAKE_KEY"}])
os.environ['FAKE_KEY']='x'; os.environ['AI_ROUTER_ENABLED']='1'
from services import llm_parser
async def fake_post(url, headers, payload):
    body={"choices":[{"message":{"content":'{"error": "Missing data"}'}}]}
    return True, body, 200, None
llm_parser._post_with_retries = fake_post
async def main():
    for i in range(4):
        res = await llm_parser.parse_with_llm("hello not a signal %d"%i)
        print('msg',i,'->',res)
asyncio.run(main())
