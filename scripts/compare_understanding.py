"""Compare candidate understanding against the same synthetic cases.

DeepSeek is called once per case. Set DEEPSEEK_API_KEY and DEEPSEEK_MODEL
or configure them through the project's .env before running this script.
"""
import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from patient_ops_agent.clock import FixedClock
from patient_ops_agent.eval_runner import compute_metrics, evaluate_case, load_cases
from patient_ops_agent.llm import DeepSeekUnderstandingProvider, RuleBasedUnderstandingProvider
from patient_ops_agent.settings import Settings


async def compare(dataset_path, output):
    settings = Settings()
    settings.validate_llm_configuration()
    if not settings.deepseek_api_key or not settings.deepseek_model:
        raise ValueError("DEEPSEEK_API_KEY and DEEPSEEK_MODEL are required")
    dataset = load_cases(dataset_path)
    provider = DeepSeekUnderstandingProvider(settings.deepseek_api_key.get_secret_value(),
        settings.deepseek_model, settings.deepseek_base_url, settings.llm_timeout_seconds)
    rule = RuleBasedUnderstandingProvider(FixedClock(datetime.fromisoformat(dataset['business_clock'])))
    limit = asyncio.Semaphore(3)

    async def run_real(case):
        async with limit:
            return await evaluate_case(provider, case, dataset['business_clock'])

    real_results = await asyncio.gather(*(run_real(case) for case in dataset['cases']))
    rule_results = [await evaluate_case(rule, case, dataset['business_clock']) for case in dataset['cases']]
    result = {
        'timestamp': datetime.now().astimezone().isoformat(), 'model': settings.deepseek_model,
        'dataset': dataset_path, 'dataset_version': dataset['dataset_version'],
        'business_clock': dataset['business_clock'], 'real_api_calls': len(real_results),
        'real_metrics': compute_metrics(real_results), 'rule_metrics': compute_metrics(rule_results),
        'real_cases': [asdict(item) for item in real_results],
        'rule_cases': [asdict(item) for item in rule_results],
    }
    Path(output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f"cases={len(real_results)} model_intent={result['real_metrics']['intent_accuracy']}% "
          f"rule_intent={result['rule_metrics']['intent_accuracy']}%")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--dataset', default='data/eval/llm_golden_cases.yaml')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    asyncio.run(compare(args.dataset, args.output))


if __name__ == '__main__':
    main()
