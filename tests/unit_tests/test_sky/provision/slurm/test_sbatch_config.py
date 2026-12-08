"""Unit tests for sbatch_options support in Slurm provisioner."""

import subprocess
import unittest.mock as mock

import jsonschema
import pytest

from sky.adaptors import slurm as slurm_adaptor
from sky.provision.slurm import instance as slurm_instance
from sky.provision.slurm.instance import _build_custom_sbatch_directives
from sky.provision.slurm.instance import _build_gres_directive
from sky.provision.slurm.instance import _build_sbatch_directives
from sky.provision.slurm.instance import _compute_time_directive
from sky.provision.slurm.instance import _SBATCH_PROTECTED_OPTIONS
from sky.utils.schemas import get_config_schema


class TestBuildCustomSbatchDirectives:
    """Test _build_custom_sbatch_directives()."""

    def test_empty_config(self):
        assert _build_custom_sbatch_directives({}) == ''

    def test_string_value(self):
        result = _build_custom_sbatch_directives({'qos': 'high'})
        assert result == '\n#SBATCH --qos=high'

    def test_numeric_value(self):
        result = _build_custom_sbatch_directives({'nice': 100})
        assert result == '\n#SBATCH --nice=100'

    def test_boolean_true_flag(self):
        result = _build_custom_sbatch_directives({'exclusive': True})
        assert result == '\n#SBATCH --exclusive'

    def test_boolean_false_omitted(self):
        result = _build_custom_sbatch_directives({'exclusive': False})
        assert result == ''

    def test_null_omitted(self):
        result = _build_custom_sbatch_directives({'qos': None})
        assert result == ''

    def test_multiple_options_sorted(self):
        result = _build_custom_sbatch_directives({
            'qos': 'high',
            'account': 'research',
            'constraint': 'skylake',
        })
        # Leading newline for f-string insertion, then sorted directives.
        lines = result.strip().split('\n')
        assert lines == [
            '#SBATCH --account=research',
            '#SBATCH --constraint=skylake',
            '#SBATCH --qos=high',
        ]

    def test_mixed_values(self):
        result = _build_custom_sbatch_directives({
            'qos': 'normal',
            'exclusive': True,
            'nice': 50,
            'comment': None,
        })
        lines = result.strip().split('\n')
        assert '#SBATCH --exclusive' in lines
        assert '#SBATCH --nice=50' in lines
        assert '#SBATCH --qos=normal' in lines
        assert len(lines) == 3  # None should be omitted

    def test_underscore_normalized_to_hyphen(self):
        result = _build_custom_sbatch_directives({'mail_type': 'END'})
        assert result == '\n#SBATCH --mail-type=END'

    def test_protected_option_skipped(self):
        result = _build_custom_sbatch_directives({'job-name': 'my-job'})
        assert result == ''

    def test_protected_option_with_underscore_skipped(self):
        result = _build_custom_sbatch_directives({'cpus_per_task': 4})
        assert result == ''

    def test_protected_option_partition_skipped(self):
        result = _build_custom_sbatch_directives({'partition': 'gpu'})
        assert result == ''

    def test_requeue_flag_cannot_override_no_requeue(self):
        result = _build_custom_sbatch_directives({'requeue': True})
        assert result == ''

    @pytest.mark.parametrize('value', [True, 'value'])
    def test_hold_is_protected(self, value):
        # The job is submitted held and released by SkyPilot once verified,
        # which would release a user's own hold too.
        assert 'hold' in _SBATCH_PROTECTED_OPTIONS
        result = _build_custom_sbatch_directives({'hold': value})
        assert result == ''

    @pytest.mark.parametrize('option', sorted(_SBATCH_PROTECTED_OPTIONS))
    def test_all_protected_options_skipped(self, option):
        result = _build_custom_sbatch_directives({option: 'value'})
        assert result == ''

    def test_protected_options_skipped_non_protected_kept(self):
        result = _build_custom_sbatch_directives({
            'job-name': 'my-job',
            'qos': 'high',
            'nodes': 4,
        })
        assert result == '\n#SBATCH --qos=high'

    def test_newline_in_value_raises(self):
        with pytest.raises(ValueError, match='Newline'):
            _build_custom_sbatch_directives({'comment': 'foo\nbar'})

    def test_newline_in_key_raises(self):
        with pytest.raises(ValueError, match='Newline'):
            _build_custom_sbatch_directives({'foo\nbar': 'value'})

    @pytest.mark.parametrize('value', [
        'foo; rm -rf /',
        'foo && echo pwned',
        'foo | cat /etc/passwd',
        '$(whoami)',
        '`whoami`',
        'foo > /tmp/out',
        'foo < /dev/null',
        'foo\' || echo pwned #',
    ])
    def test_shell_metacharacters_safe_in_comment(self, value):
        """Shell metacharacters are safe because #SBATCH lines are comments.

        Verify by actually executing the directive as a bash script and
        checking that only the sentinel value is produced (i.e. the
        metacharacters in the comment were not executed).
        """
        result = _build_custom_sbatch_directives({'comment': value})
        assert f'#SBATCH --comment={value}' in result
        # Run the directive + a sentinel echo as a real bash script.
        script = result.strip() + '\necho SAFE'
        proc = subprocess.run(['bash', '-c', script],
                              capture_output=True,
                              text=True,
                              check=False)
        assert proc.stdout.strip() == 'SAFE'

    def test_non_protected_options_allowed(self):
        allowed_options = {
            'qos': 'normal',
            'account': 'research',
            'constraint': 'skylake|cascadelake',
            'reservation': 'gpu-reservation',
            'exclude': 'node[001-003]',
            'nodelist': 'node[010-020]',
            'comment': 'SkyPilot managed',
            'mail-type': 'END',
            'mail-user': 'user@example.com',
        }
        result = _build_custom_sbatch_directives(allowed_options)
        for key, value in allowed_options.items():
            assert f'#SBATCH --{key}={value}' in result

    def test_time_no_longer_protected(self):
        """`time` is now user-overridable (issue #9370)."""
        assert 'time' not in _SBATCH_PROTECTED_OPTIONS
        result = _build_custom_sbatch_directives({'time': '2:00:00'})
        assert result == '\n#SBATCH --time=2:00:00'

    def test_time_short_form_allowed(self):
        result = _build_custom_sbatch_directives({'t': '5'})
        assert result == '\n#SBATCH --t=5'

    def test_time_validator_wired(self):
        """Smoke test that validate_sbatch_time runs when key is 'time'.

        Exhaustive accepted/rejected format coverage lives in
        TestValidateSbatchTime (test_slurm_utils.py); this test only
        verifies the validator is called from the build path.
        """
        # Accepted format passes through.
        result = _build_custom_sbatch_directives({'time': '4:00:00'})
        assert result == '\n#SBATCH --time=4:00:00'
        # Rejected format raises with our error message.
        with pytest.raises(ValueError, match='Invalid slurm.sbatch_options'):
            _build_custom_sbatch_directives({'time': 'garbage'})

    def test_time_short_form_invalid_raises(self):
        """Validator is also wired for the short form 't'."""
        with pytest.raises(ValueError, match='Invalid slurm.sbatch_options'):
            _build_custom_sbatch_directives({'t': 'bogus'})


class TestBuildGresDirective:
    """Test _build_gres_directive() merges GPU and user-supplied GRES."""

    def test_no_gres(self):
        assert _build_gres_directive({}, None, 0) == ''

    def test_typed_gpu(self):
        assert (_build_gres_directive({}, 'H100',
                                      8) == '#SBATCH --gres=gpu:H100:8')

    @pytest.mark.parametrize('accelerator_type', [None, 'none', 'NONE'])
    def test_untyped_gpu(self, accelerator_type):
        assert (_build_gres_directive({}, accelerator_type,
                                      2) == '#SBATCH --gres=gpu:2')

    def test_user_gres_appended_to_gpu(self):
        result = _build_gres_directive({'gres': 'scratch:300G'}, 'H200', 1)
        assert result == '#SBATCH --gres=gpu:H200:1,scratch:300G'

    def test_user_gres_without_gpu(self):
        result = _build_gres_directive({'gres': 'scratch:300G'}, None, 0)
        assert result == '#SBATCH --gres=scratch:300G'

    def test_multiple_user_gres_entries(self):
        result = _build_gres_directive({'gres': ' scratch:300G, ,shard:2 '},
                                       'H100', 1)
        assert result == '#SBATCH --gres=gpu:H100:1,scratch:300G,shard:2'

    @pytest.mark.parametrize('user_gres', ['gpu:h100:4', 'gpu:2', 'gpu'])
    def test_user_gpu_gres_skipped(self, user_gres):
        result = _build_gres_directive({'gres': f'{user_gres},scratch:1G'},
                                       'H100', 1)
        assert result == '#SBATCH --gres=gpu:H100:1,scratch:1G'

    @pytest.mark.parametrize('user_gres', [None, False, ''])
    def test_empty_user_gres_ignored(self, user_gres):
        assert (_build_gres_directive({'gres': user_gres}, 'H100',
                                      1) == '#SBATCH --gres=gpu:H100:1')

    @pytest.mark.parametrize('user_gres', [True, 1, 2.5])
    def test_non_string_user_gres_ignored(self, user_gres):
        assert (_build_gres_directive({'gres': user_gres}, 'H100',
                                      1) == '#SBATCH --gres=gpu:H100:1')
        assert _build_gres_directive({'gres': user_gres}, None, 0) == ''

    def test_newline_in_user_gres_raises(self):
        with pytest.raises(ValueError, match='Newline'):
            _build_gres_directive({'gres': 'scratch:1G\n#SBATCH --x'}, None, 0)

    def test_not_emitted_as_custom_directive(self):
        result = _build_custom_sbatch_directives({
            'gres': 'scratch:300G',
            'qos': 'high',
        })
        assert result == '\n#SBATCH --qos=high'


class TestComputeTimeDirective:
    """Test _compute_time_directive() fallback dispatch."""

    @staticmethod
    def _partition(maxtime=None, default_time=None):
        return slurm_adaptor.SlurmPartition(
            name='cpu',
            is_default=True,
            maxtime=maxtime,
            default_time=default_time,
        )

    def test_user_supplied_time_skips_auto_directive(self):
        """User-supplied --time wins; auto-generated directive omitted."""
        partition = self._partition(maxtime=3600, default_time='01:00:00')
        result = _compute_time_directive({'time': '4:00:00'}, partition, 'cpu')
        assert result == ''

    def test_user_supplied_short_form_skips_auto_directive(self):
        partition = self._partition(maxtime=3600, default_time='01:00:00')
        result = _compute_time_directive({'t': '5'}, partition, 'cpu')
        assert result == ''

    def test_default_time_used_only_when_maxtime_unset(self):
        """Partition has DefaultTime but no MaxTime; omit --time so Slurm applies it.

        This is the #9370 fix: pre-existing code would emit
        --time=UNLIMITED here, which the backfill scheduler refuses to
        schedule ahead of maintenance reservations.
        """
        partition = self._partition(maxtime=None, default_time='01:00:00')
        result = _compute_time_directive({}, partition, 'cpu')
        assert result == ''

    def test_maxtime_wins_when_both_set(self):
        """When both MaxTime and DefaultTime are set, MaxTime wins.

        Preserves SkyPilot's longstanding behavior of always emitting
        --time=MaxTime. See `TODO(kevin)` in `_compute_time_directive`
        for arguments to reconsider this priority later.
        """
        partition = self._partition(maxtime=3600, default_time='00:15:00')
        result = _compute_time_directive({}, partition, 'cpu')
        # MaxTime (1h), not DefaultTime (15min).
        assert result == '#SBATCH --time=0-01:00:00'

    def test_no_maxtime_no_default_warns_and_emits_nothing(self, monkeypatch):
        """No MaxTime and no DefaultTime — warn and emit nothing."""
        partition = self._partition()
        # The `sky` logger has propagate=False, so caplog cannot observe
        # it. Mock the module logger's `warning` directly.
        warning_mock = mock.MagicMock()
        monkeypatch.setattr(slurm_instance.logger, 'warning', warning_mock)
        result = _compute_time_directive({}, partition, 'gpu')
        assert result == ''
        warning_mock.assert_called_once()
        msg = warning_mock.call_args.args[0]
        assert 'no MaxTime or DefaultTime' in msg
        assert 'gpu' in msg

    def test_explicit_null_time_treated_as_unset(self):
        """sbatch_options.time=null behaves the same as not setting it."""
        partition = self._partition(maxtime=3600)
        result = _compute_time_directive({'time': None}, partition, 'cpu')
        # MaxTime fallback kicks in because user did not actually supply time.
        assert result == '#SBATCH --time=0-01:00:00'

    def test_false_time_falls_through_to_auto(self):
        """sbatch_options.time=False is equivalent to not setting the key.

        Mirrors _build_custom_sbatch_directives, which skips None/False
        values. Without this alignment, `time: false` would silently
        bypass both the user directive and the auto fallback.
        """
        partition = self._partition(maxtime=3600)
        result = _compute_time_directive({'time': False}, partition, 'cpu')
        assert result == '#SBATCH --time=0-01:00:00'


class TestBuildSbatchDirectives:
    """Test _build_sbatch_directives() combines auto --time + user options."""

    @staticmethod
    def _partition(maxtime=None, default_time=None):
        return slurm_adaptor.SlurmPartition(name='cpu',
                                            is_default=True,
                                            maxtime=maxtime,
                                            default_time=default_time)

    def test_only_auto_time(self):
        """Partition has MaxTime, user has no options."""
        result = _build_sbatch_directives({}, self._partition(maxtime=3600),
                                          'cpu')
        assert result == '\n#SBATCH --time=0-01:00:00'

    def test_only_user_options(self):
        """No auto --time, user supplies other options."""
        result = _build_sbatch_directives(
            {'qos': 'high'}, self._partition(default_time='01:00:00'), 'cpu')
        assert result == '\n#SBATCH --qos=high'

    def test_both_auto_time_and_user_options(self):
        """Auto --time and user options both present, no double newline."""
        result = _build_sbatch_directives({'qos': 'high'},
                                          self._partition(maxtime=3600), 'cpu')
        assert result == '\n#SBATCH --time=0-01:00:00\n#SBATCH --qos=high'

    def test_user_time_replaces_auto_time(self):
        """User-supplied time wins; only the user's --time appears."""
        result = _build_sbatch_directives({'time': '2:00:00'},
                                          self._partition(maxtime=3600), 'cpu')
        assert result == '\n#SBATCH --time=2:00:00'

    def test_time_aliases_emit_one_directive(self):
        result = _build_sbatch_directives({
            't': '1:00:00',
            'time': '2:00:00',
        }, self._partition(maxtime=3600), 'cpu')
        assert result == '\n#SBATCH --time=2:00:00'

    @pytest.mark.parametrize('options,expected', [
        ({
            'time': 0
        }, '--time=0'),
        ({
            't': 0
        }, '--t=0'),
        ({
            'time': '0'
        }, '--time=0'),
        ({
            'time': 0,
            't': '1:00:00'
        }, '--time=0'),
    ])
    def test_zero_time_is_explicit_unlimited(self, options, expected):
        result = _build_sbatch_directives(options,
                                          self._partition(maxtime=3600), 'cpu')
        assert result == f'\n#SBATCH {expected}'


class TestSubmissionPartitionInfo:

    @pytest.mark.parametrize('maxtimes,defaults,compatible', [
        ((3600, 3600), (None, None), True),
        ((3600, 7200), (None, None), False),
        ((None, None), ('01:00:00', '02:00:00'), False),
        ((None, None), ('01:00:00', '01:00:00'), True),
        ((None, None), (None, '01:00:00'), False),
    ])
    @pytest.mark.parametrize('options', [{}, {
        'time': '00:30:00'
    }, {
        't': '30'
    }, {
        'time': False
    }, {
        'time': 0
    }, {
        't': 0
    }])
    def test_joint_time_defaults(self, monkeypatch, maxtimes, defaults,
                                 compatible, options):
        inventory = {
            name: slurm_adaptor.SlurmPartition(name, False, maximum, default)
            for name, maximum, default in zip(('cpu-a',
                                               'cpu-b'), maxtimes, defaults)
        }
        monkeypatch.setattr(slurm_instance.slurm_utils, 'get_partition_infos',
                            lambda _: inventory)
        explicit = any(value is not None and value is not False
                       for value in options.values())
        if compatible or explicit:
            result = slurm_instance.get_submission_partition_info(
                'cluster', 'cpu-a,cpu-b', options)
            assert result == inventory['cpu-a']
            directives = _build_sbatch_directives(options, result,
                                                  'cpu-a,cpu-b')
            assert directives.count('#SBATCH --time=') + directives.count(
                '#SBATCH --t=') <= 1
        else:
            with pytest.raises(ValueError, match='incompatible time defaults'):
                slurm_instance.get_submission_partition_info(
                    'cluster', 'cpu-a,cpu-b', options)

    def test_missing_joint_member_rejected_even_with_explicit_time(
            self, monkeypatch):
        monkeypatch.setattr(slurm_instance.slurm_utils, 'get_partition_infos',
                            lambda _: {})
        with pytest.raises(ValueError, match='Partitions missing'):
            slurm_instance.get_submission_partition_info(
                'cluster', 'cpu-a,cpu-b', {'time': '00:30:00'})

    def test_single_partition_keeps_native_lookup(self, monkeypatch):
        info = slurm_adaptor.SlurmPartition('cpu', False, None, '01:00:00')
        lookup = mock.Mock(return_value=info)
        monkeypatch.setattr(slurm_instance.slurm_utils, 'get_partition_info',
                            lookup)
        assert slurm_instance.get_submission_partition_info(
            'cluster', 'cpu', {}) == info
        lookup.assert_called_once_with('cluster', 'cpu')

    @pytest.mark.parametrize('selection', [
        '',
        ',cpu-a',
        'cpu-a,',
        'cpu-a,,cpu-b',
        'cpu-a,cpu-a',
        ' cpu-a',
        'cpu-a, cpu-b',
    ])
    def test_malformed_selection_rejected_at_submission_boundary(
            self, monkeypatch, selection):
        lookup = mock.Mock()
        monkeypatch.setattr(slurm_instance.slurm_utils, 'get_partition_info',
                            lookup)
        monkeypatch.setattr(slurm_instance.slurm_utils, 'get_partition_infos',
                            lookup)
        with pytest.raises(ValueError,
                           match='Invalid Slurm partition selection'):
            slurm_instance.get_submission_partition_info(
                'cluster', selection, {'time': 0})
        lookup.assert_not_called()


class TestSbatchConfigSchema:
    """Test sbatch_options schema validation in config YAML."""

    def _validate(self, config):
        """Validate a config dict against the SkyPilot config schema."""
        schema = get_config_schema()
        jsonschema.validate(instance=config, schema=schema)

    def test_valid_cloud_level(self):
        self._validate({
            'slurm': {
                'sbatch_options': {
                    'qos': 'high',
                    'account': 'research',
                }
            }
        })

    def test_valid_cluster_level(self):
        self._validate({
            'slurm': {
                'cluster_configs': {
                    'mycluster': {
                        'sbatch_options': {
                            'qos': 'high',
                            'constraint': 'skylake',
                        }
                    }
                }
            }
        })

    def test_valid_partition_level(self):
        self._validate({
            'slurm': {
                'cluster_configs': {
                    'mycluster': {
                        'partition_configs': {
                            'gpu': {
                                'sbatch_options': {
                                    'qos': 'gpu-qos',
                                }
                            }
                        }
                    }
                }
            }
        })

    def test_valid_all_three_levels(self):
        self._validate({
            'slurm': {
                'sbatch_options': {
                    'account': 'default-account',
                },
                'cluster_configs': {
                    'mycluster': {
                        'sbatch_options': {
                            'qos': 'high',
                        },
                        'partition_configs': {
                            'gpu': {
                                'sbatch_options': {
                                    'constraint': 'a100',
                                }
                            }
                        },
                    }
                }
            }
        })

    def test_valid_value_types(self):
        self._validate({
            'slurm': {
                'sbatch_options': {
                    'qos': 'high',
                    'nice': 100,
                    'exclusive': True,
                    'requeue': False,
                    'comment': None,
                }
            }
        })

    def test_invalid_nested_object_value(self):
        with pytest.raises(jsonschema.ValidationError):
            self._validate({
                'slurm': {
                    'sbatch_options': {
                        'qos': {
                            'nested': 'not allowed'
                        },
                    }
                }
            })

    def test_invalid_list_value(self):
        with pytest.raises(jsonschema.ValidationError):
            self._validate(
                {'slurm': {
                    'sbatch_options': {
                        'qos': ['not', 'a', 'list'],
                    }
                }})

    def test_invalid_newline_in_value(self):
        with pytest.raises(jsonschema.ValidationError):
            self._validate({
                'slurm': {
                    'sbatch_options': {
                        'comment': 'innocent\ntouch /tmp/pwned',
                    }
                }
            })
