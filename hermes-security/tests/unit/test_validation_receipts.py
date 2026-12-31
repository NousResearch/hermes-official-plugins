import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
import pytest
from hermes_security.validation.receipts import static_receipt, next_evidence_state, build_receipt, validate_receipt, redact_output
from hermes_security.validation.plans import execution_limits, control_spec
from hermes_security.target.redact import redact_secrets
from hermes_security.errors import ValidationError, PolicyDenied

def test_static_and_transitions():
    r=static_receipt({'candidateId':'c'},checks={k:{'checked':True,'notes':'reviewed'} for k in ['source','control','sink','boundary','counterevidence']})
    assert r['status']=='NOT_RUN' and next_evidence_state('candidate',r)=='source_supported'
    for state in ['candidate','source_supported','rejected','inconclusive']:
        assert next_evidence_state(state,r)!='runtime_confirmed'
    assert next_evidence_state('runtime_confirmed',r)=='runtime_confirmed'
    with pytest.raises(ValidationError): static_receipt({},checks={})
    r['status']='passed'
    with pytest.raises(ValidationError): validate_receipt(r)

def test_runtime_receipt():
    r=build_receipt({'candidateId':'c','level':'local-safe','kind':'local-command'},status='passed',positive={'ran':True,'complete':True,'matched':True},negative={'ran':True,'complete':True,'matched':False},output='token=top-secret')
    assert 'top-secret' not in str(r) and next_evidence_state('candidate',r)=='runtime_confirmed'
    assert next_evidence_state('runtime_confirmed',r)=='runtime_confirmed'
    inconclusive = build_receipt({'candidateId':'c','level':'local-safe','kind':'local-command'}, status='inconclusive',
                                 positive={'ran':True,'complete':True,'matched':False},
                                 negative={'ran':True,'complete':True,'matched':False})
    assert next_evidence_state('runtime_confirmed',inconclusive)=='inconclusive'
    r['negative']['ran']=False
    with pytest.raises(ValidationError): validate_receipt(r)
    assert 'value' not in redact_output('password=value')

def test_limits_and_controls():
    assert execution_limits({})==(10,65536)
    for p in [{'timeoutS':0},{'timeoutS':float('nan')},{'maxOutputBytes':0}]:
        with pytest.raises(PolicyDenied): execution_limits(p)
    with pytest.raises(PolicyDenied): control_spec({'positiveControl':{},'negativeControl':{}},1)


def test_redact_output_covers_all_store_secret_shapes_and_truncation_boundary():
    jwt = '.'.join(['ey' + 'J' + 'a' * 20, 'b' * 20, 'c' * 20])
    gh_pat = 'github_' + 'pat_' + 'A1b2C3d4E5f6G7h8I9j0K1_L2m3N4'
    slack = 'xox' + 'b-' + '1234567890-1234567890-AbCdEfGhIjKlMnOp'
    stripe_sk = 'sk_' + 'live_' + 'AbCdEfGhIjKlMnOpQrStUvWx'
    stripe_rk = 'rk_' + 'live_' + 'AbCdEfGhIjKlMnOpQrStUvWx'
    json_secret = 'x9K2mP7q' + 'R4sT8vW1'
    bearer = 'Bearer ' + 'AbCdEf1234567890xyz'
    openai_sk = 'sk-' + 'AbCdEfGhIjKlMnOpQrStUvWx'

    samples = [
        (jwt, f'MARKER {jwt}'),
        (gh_pat, f'MARKER {gh_pat}'),
        (slack, f'MARKER {slack}'),
        (stripe_sk, f'MARKER {stripe_sk}'),
        (stripe_rk, f'MARKER {stripe_rk}'),
        (json_secret, f'MARKER {{"token": "{json_secret}"}}'),
        ('AbCdEf1234567890xyz', f'Authorization: {bearer}'),
        (openai_sk, f'key {openai_sk}'),
        (jwt, 'a' * 3990 + jwt + 'z' * 50),
        (json_secret, 'a' * 3985 + f'{{"token": "{json_secret}"}}' + 'z' * 50),
        ('AbCdEf1234567890xyz', f'{{"token": "aaa {bearer} bbb"}}'),
    ]
    for raw, output in samples:
        r = build_receipt(
            {'candidateId': 'c', 'level': 'local-safe', 'kind': 'local-command'},
            status='passed',
            positive={'ran': True, 'complete': True, 'matched': True},
            negative={'ran': True, 'complete': True, 'matched': False},
            output=output,
            notes=[output],
        )
        assert raw not in r['outputExcerpt']
        assert len(r['outputExcerpt']) <= 4000
        assert redact_secrets(r['outputExcerpt'])[0] == r['outputExcerpt']
        assert redact_secrets(r['notes'][0])[0] == r['notes'][0]


def test_build_receipt_boundary_cut_never_creates_store_rejected_excerpt():
    samples = [
        '{"token": getSessionTokenFromCache(req)}',
        '{"api_key": explicit_key_name_here}',
        'x-' + 'AKIA' + '1234567890ABCDEF',
    ]
    for sample in samples:
        for pad in range(3940, 4010):
            output = 'a' * pad + sample + 'z' * 80
            r = build_receipt(
                {'candidateId': 'c', 'level': 'local-safe', 'kind': 'local-command'},
                status='passed',
                positive={'ran': True, 'complete': True, 'matched': True},
                negative={'ran': True, 'complete': True, 'matched': False},
                output=output,
            )
            assert len(r['outputExcerpt']) <= 4000
            assert redact_secrets(r['outputExcerpt'])[0] == r['outputExcerpt']
