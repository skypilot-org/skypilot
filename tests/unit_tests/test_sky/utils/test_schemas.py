"""Tests for schemas.py"""
import os
import unittest
from unittest import mock

import jsonschema

from sky.server import plugins
from sky.skylet import constants
from sky.utils import schemas


class TestResourcesSchema(unittest.TestCase):
    """Tests for the resources schema in schemas.py"""

    def test_valid_infra_configs(self):
        """Test validation of valid infra field configs."""
        resources_schema = schemas.get_resources_schema()

        # Valid infra configurations
        valid_infra_configs = [
            {
                'infra': 'aws'
            },
            {
                'infra': 'gcp'
            },
            {
                'infra': 'azure'
            },
            {
                'infra': 'kubernetes'
            },
            {
                'infra': 'aws/us-east-1'
            },
            {
                'infra': 'aws/us-east-1/us-east-1a'
            },
            {
                'infra': 'gcp/us-central1'
            },
            {
                'infra': 'k8s/my-cluster-ctx'
            },
            {
                'infra': 'kubernetes/my/complex/context/path'
            },
            {
                'infra': '*'
            },
            {
                'infra': '*/us-east-1'
            },
            {
                'infra': '*/us-east-1/us-east-1a'
            },
            {
                'infra': '*/*'
            },
            {
                'infra': '*/*/us-east-1a'
            },
        ]

        for config in valid_infra_configs:
            # Should not raise an exception
            jsonschema.validate(instance=config, schema=resources_schema)

    def test_invalid_infra_type(self):
        """Test validation rejects invalid infra field types."""
        resources_schema = schemas.get_resources_schema()

        # Invalid infra configurations - wrong type
        invalid_type_config = {'infra': 123}  # Not a string
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=invalid_type_config,
                                schema=resources_schema)

    def test_invalid_infra_format(self):
        """Test validation rejects invalid infra field formats."""
        resources_schema = schemas.get_resources_schema()

        # Invalid formats
        invalid_formats = [
            {
                'infra': 'aws/'
            },  # Trailing slash without region
            {
                'infra': 'aws//us-east-1a'
            },  # Empty region
            {
                'infra': '/us-east-1'
            },  # Missing cloud
            {
                'infra': 'aws/us-east-1/zone/extra'
            },  # Too many segments
            {
                'infra': 'invalid-cloud/us-east-1'
            },  # Invalid cloud name
            {
                'infra': 'invalid-cloud'
            },  # Invalid cloud name without region
            {
                'infra': '**/us-east-1'
            },  # Multiple asterisks (invalid syntax)
        ]

        for config in invalid_formats:
            with self.assertRaises(
                    jsonschema.exceptions.ValidationError,
                    msg=f"Expected '{config['infra']}' to be rejected"):
                jsonschema.validate(instance=config, schema=resources_schema)

    def test_valid_priority_configs(self):
        """Test validation of valid priority field configs."""
        resources_schema = schemas.get_resources_schema()

        # Valid priority configurations
        valid_priority_configs = [
            {
                'priority': 0
            },  # Minimum value
            {
                'priority': 500
            },  # Middle value
            {
                'priority': 1000
            },  # Maximum value
            {
                'cpus': 4,
                'priority': 750
            },  # With other fields
        ]

        for config in valid_priority_configs:
            # Should not raise an exception
            jsonschema.validate(instance=config, schema=resources_schema)

    def test_invalid_priority_configs(self):
        """Test validation rejects invalid priority field configs."""
        resources_schema = schemas.get_resources_schema()

        # Invalid priority configurations
        invalid_priority_configs = [
            {
                'priority': constants.MIN_PRIORITY - 1
            },  # Below minimum
            {
                'priority': constants.MAX_PRIORITY + 1
            },  # Above maximum
            {
                'priority': 'high'
            },  # Not an integer
            {
                'priority': 500.5
            },  # Not an integer
            {
                'priority': None
            },  # None (should be omitted instead)
            {
                'priority': True
            },  # Boolean
        ]

        for config in invalid_priority_configs:
            with self.assertRaises(
                    jsonschema.exceptions.ValidationError,
                    msg=f"Expected priority config {config} to be rejected"):
                jsonschema.validate(instance=config, schema=resources_schema)


class TestRbacSchema(unittest.TestCase):
    """Tests for rbac.restrict_config_to_admins in the config schema."""

    def setUp(self):
        """Set up test fixtures."""
        self._saved_plugins_loaded = plugins._plugins_loaded
        # Enable strict validation so additionalProperties is enforced.
        plugins._plugins_loaded = True
        self._env_patcher = mock.patch.dict(
            'os.environ', {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
        self._env_patcher.start()
        self.config_schema = schemas.get_config_schema()

    def tearDown(self):
        self._env_patcher.stop()
        plugins._plugins_loaded = self._saved_plugins_loaded

    def test_restrict_config_to_admins_accepts_bool(self):
        for value in (True, False):
            jsonschema.validate(
                instance={'rbac': {
                    'restrict_config_to_admins': value
                }},
                schema=self.config_schema)

    def test_restrict_config_to_admins_rejects_non_bool(self):
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(
                instance={'rbac': {
                    'restrict_config_to_admins': 'yes'
                }},
                schema=self.config_schema)


class TestWorkspaceSchema(unittest.TestCase):
    """Tests for the workspace schema in schemas.py"""

    def setUp(self):
        """Set up test fixtures."""
        self._saved_plugins_loaded = plugins._plugins_loaded
        # Enable strict validation so workspace tests check
        # additionalProperties enforcement.
        plugins._plugins_loaded = True
        self._env_patcher = mock.patch.dict(
            'os.environ', {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
        self._env_patcher.start()
        self.config_schema = schemas.get_config_schema()
        self.workspaces_schema = self.config_schema['properties']['workspaces']

    def tearDown(self):
        self._env_patcher.stop()
        plugins._plugins_loaded = self._saved_plugins_loaded

    def test_valid_workspace_configs(self):
        """Test validation of valid workspace configurations."""
        # Valid workspace configurations
        valid_workspace_configs = [
            # Empty workspace
            {},
            # Workspace with disabled cloud
            {
                'my-workspace': {
                    'aws': {
                        'disabled': True
                    }
                }
            },
            # GCP with project_id
            {
                'my-workspace': {
                    'gcp': {
                        'project_id': 'my-project',
                        'disabled': False
                    }
                }
            },
            # GCP with only project_id
            {
                'my-workspace': {
                    'gcp': {
                        'project_id': 'my-project'
                    }
                }
            },
            # GCP with only disabled
            {
                'my-workspace': {
                    'gcp': {
                        'disabled': True
                    }
                }
            },
            # Multiple clouds
            {
                'my-workspace': {
                    'aws': {
                        'disabled': False
                    },
                    'gcp': {
                        'project_id': 'my-project',
                        'disabled': False
                    },
                    'azure': {
                        'disabled': True
                    }
                }
            },
            # Multiple workspaces
            {
                'workspace-1': {
                    'aws': {
                        'disabled': False
                    }
                },
                'workspace-2': {
                    'gcp': {
                        'project_id': 'other-project'
                    }
                }
            }
        ]

        for config in valid_workspace_configs:
            # Should not raise an exception
            try:
                jsonschema.validate(instance=config,
                                    schema=self.workspaces_schema)
            except jsonschema.exceptions.ValidationError as e:
                self.fail(f"Valid config {config} was rejected: {e}")

    def test_allowed_queues_take_one_name_per_entry(self):
        """Each allowed queue entry is a single queue name."""
        for cloud in ('kubernetes', 'slurm'):
            for queues, valid in ((['a', 'b'], True), (['a,b'], False),
                                  (['a b'], False), ([''], False)):
                config = {'ws': {cloud: {'quota': {'allowed_queues': queues}}}}
                if valid:
                    jsonschema.validate(instance=config,
                                        schema=self.workspaces_schema)
                else:
                    with self.assertRaises(
                            jsonschema.exceptions.ValidationError):
                        jsonschema.validate(instance=config,
                                            schema=self.workspaces_schema)

    def test_non_gcp_clouds_only_allow_disabled(self):
        """Test that non-GCP clouds only allow 'disabled' property."""
        # Test that all non-GCP clouds only accept 'disabled' property
        non_gcp_clouds = ['aws', 'azure', 'kubernetes', 'oci', 'nebius']

        for cloud in non_gcp_clouds:
            # Valid: only disabled
            valid_config = {'my-workspace': {cloud: {'disabled': True}}}
            try:
                jsonschema.validate(instance=valid_config,
                                    schema=self.workspaces_schema)
            except jsonschema.exceptions.ValidationError as e:
                self.fail(f"Valid config for {cloud} was rejected: {e}")

            # Invalid: additional property should be rejected
            invalid_config = {
                'my-workspace': {
                    cloud: {
                        'disabled': True,
                        'project_id': 'should-not-be-allowed'
                    }
                }
            }
            with self.assertRaises(
                    jsonschema.exceptions.ValidationError,
                    msg=f"Config with extra property for {cloud} should be "
                    f"rejected"):
                jsonschema.validate(instance=invalid_config,
                                    schema=self.workspaces_schema)

    def test_gcp_allows_project_id_and_disabled(self):
        """Test that GCP allows both 'project_id' and 'disabled' properties."""
        # Valid: both project_id and disabled
        valid_configs = [{
            'my-workspace': {
                'gcp': {
                    'project_id': 'my-project',
                    'disabled': False
                }
            }
        }, {
            'my-workspace': {
                'gcp': {
                    'project_id': 'my-project'
                }
            }
        }, {
            'my-workspace': {
                'gcp': {
                    'disabled': True
                }
            }
        }]

        for config in valid_configs:
            try:
                jsonschema.validate(instance=config,
                                    schema=self.workspaces_schema)
            except jsonschema.exceptions.ValidationError as e:
                self.fail(f"Valid GCP config {config} was rejected: {e}")

    def test_gcp_rejects_invalid_additional_properties(self):
        """Test that GCP rejects invalid additional properties."""
        # Invalid: additional property not allowed for GCP either
        invalid_config = {
            'my-workspace': {
                'gcp': {
                    'project_id': 'my-project',
                    'disabled': False,
                    'invalid_property': 'should-not-be-allowed'
                }
            }
        }
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=invalid_config,
                                schema=self.workspaces_schema)

    def test_invalid_workspace_types(self):
        """Test validation rejects invalid workspace types."""
        # Invalid types
        invalid_configs = [
            'string-not-object',  # Should be object, not string
            123,  # Should be object, not number
            ['array'],  # Should be object, not array
            {
                'my-workspace': 'should-be-object'  # Workspace should be object
            },
            {
                'my-workspace': {
                    'aws': 'should-be-object'  # Cloud config should be object
                }
            },
            {
                'my-workspace': {
                    'gcp': {
                        'project_id': 123  # project_id should be string
                    }
                }
            },
            {
                'my-workspace': {
                    'aws': {
                        'disabled': 'should-be-boolean'  # disabled should be bool
                    }
                }
            }
        ]

        for invalid_config in invalid_configs:
            with self.assertRaises(
                    jsonschema.exceptions.ValidationError,
                    msg=f"Invalid config {invalid_config} should be rejected"):
                jsonschema.validate(instance=invalid_config,
                                    schema=self.workspaces_schema)

    def test_unknown_cloud_names_rejected(self):
        """Test that unknown cloud names are rejected."""
        invalid_config = {'my-workspace': {'unknown-cloud': {'disabled': True}}}
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=invalid_config,
                                schema=self.workspaces_schema)

    def test_only_lowercase_cloud_names_allowed(self):
        """Test that only lowercase cloud names are allowed."""
        # Valid: lowercase cloud names
        valid_config = {
            'my-workspace': {
                'cloudflare': {  # Special cloud
                    'disabled': False
                }
            }
        }
        try:
            jsonschema.validate(instance=valid_config,
                                schema=self.workspaces_schema)
        except jsonschema.exceptions.ValidationError as e:
            self.fail(f"Valid lowercase config was rejected: {e}")

        # Invalid: uppercase cloud names should be rejected
        invalid_configs = [
            {
                'my-workspace': {
                    'AWS': {  # Uppercase
                        'disabled': True
                    }
                }
            },
            {
                'my-workspace': {
                    'GCP': {  # Uppercase GCP
                        'project_id': 'my-project'
                    }
                }
            },
            {
                'my-workspace': {
                    'Azure': {  # Mixed case
                        'disabled': False
                    }
                }
            }
        ]

        for config in invalid_configs:
            with self.assertRaises(
                    jsonschema.exceptions.ValidationError,
                    msg=f"Uppercase cloud config {config} should be rejected"):
                jsonschema.validate(instance=config,
                                    schema=self.workspaces_schema)

    def test_workspace_kubernetes_context_configs_allows_namespace(self):
        """`workspaces.<ws>.kubernetes.context_configs.<ctx>.namespace` validates."""
        valid_config = {
            'my-workspace': {
                'kubernetes': {
                    'context_configs': {
                        'shared-context': {
                            'namespace': 'team-a',
                        },
                    },
                },
            },
        }
        jsonschema.validate(instance=valid_config,
                            schema=self.workspaces_schema)

    def test_workspace_kubernetes_context_configs_preserves_kueue_quota(self):
        """Backward-compat: `kueue` and `quota` still validate alongside `namespace`."""
        valid_config = {
            'my-workspace': {
                'kubernetes': {
                    'context_configs': {
                        'shared-context': {
                            'namespace': 'team-a',
                            'kueue': {
                                'local_queue_name': 'team-a-queue',
                            },
                            'quota': {
                                'queue': 'team-a-quota',
                            },
                        },
                    },
                },
            },
        }
        jsonschema.validate(instance=valid_config,
                            schema=self.workspaces_schema)

    def test_workspace_kubernetes_namespace_shorthand_accepted(self):
        """`workspaces.<ws>.kubernetes.namespace` (no context) validates.

        Mirrors the `kueue`/`quota` shorthand already accepted at the
        workspace cloud level, and matches layer 2 of the resolver
        precedence in `get_effective_namespace`.
        """
        valid_config = {
            'my-workspace': {
                'kubernetes': {
                    'namespace': 'team-a',
                },
            },
        }
        jsonschema.validate(instance=valid_config,
                            schema=self.workspaces_schema)

    def test_workspace_kubernetes_namespace_shorthand_coexists(self):
        """Shorthand `namespace` validates alongside other workspace fields.

        Pins that adding the shorthand does not regress the existing
        per-context, `allowed_contexts`, `kueue`, or `quota` spellings
        when they are set in the same workspace block.
        """
        valid_config = {
            'my-workspace': {
                'kubernetes': {
                    'namespace': 'team-a',
                    'allowed_contexts': ['shared-context'],
                    'kueue': {
                        'local_queue_name': 'team-a-queue',
                    },
                    'quota': {
                        'queue': 'team-a-quota',
                    },
                    'context_configs': {
                        'shared-context': {
                            'namespace': 'team-a-shared',
                        },
                    },
                },
            },
        }
        jsonschema.validate(instance=valid_config,
                            schema=self.workspaces_schema)

    def test_workspace_kubernetes_namespace_must_be_string(self):
        """Non-string `namespace` is rejected at every workspace spelling.

        Covers both the shorthand (`workspaces.<ws>.kubernetes.namespace`)
        and the per-context spelling
        (`workspaces.<ws>.kubernetes.context_configs.<ctx>.namespace`).
        """
        invalid_configs = [
            {
                'my-workspace': {
                    'kubernetes': {
                        'namespace': 123,
                    },
                },
            },
            {
                'my-workspace': {
                    'kubernetes': {
                        'namespace': ['team-a'],
                    },
                },
            },
            {
                'my-workspace': {
                    'kubernetes': {
                        'context_configs': {
                            'shared-context': {
                                'namespace': 123,
                            },
                        },
                    },
                },
            },
            {
                'my-workspace': {
                    'kubernetes': {
                        'context_configs': {
                            'shared-context': {
                                'namespace': ['team-a'],
                            },
                        },
                    },
                },
            },
        ]
        for config in invalid_configs:
            with self.assertRaises(
                    jsonschema.exceptions.ValidationError,
                    msg=f'Invalid workspace namespace {config!r} should be '
                    'rejected'):
                jsonschema.validate(instance=config,
                                    schema=self.workspaces_schema)

    def test_workspace_slurm_sbatch_options(self):
        config = {
            'my-workspace': {
                'slurm': {
                    'disabled': False,
                    'allowed_clusters': ['my-cluster'],
                    'sbatch_options': {
                        'account': 'workspace-account',
                    },
                    'quota': {
                        'queue': 'workspace-qos',
                        'account': 'workspace-account',
                    },
                    'cluster_configs': {
                        'my-cluster': {
                            'sbatch_options': {
                                'qos': 'workspace-qos',
                            },
                            'quota': {
                                'queue': 'cluster-qos',
                            },
                            'partition_configs': {
                                'gpu': {
                                    'sbatch_options': {
                                        'constraint': 'h100',
                                    },
                                    'quota': {
                                        'queue': 'partition-qos',
                                        'account': 'partition-account',
                                    },
                                },
                            },
                        },
                    },
                },
            },
        }
        jsonschema.validate(instance=config, schema=self.workspaces_schema)

    def test_slurm_sbatch_time_follows_slurm_grammar(self):

        def workspace(time):
            return {'ws': {'slurm': {'sbatch_options': {'time': time}}}}

        for time in ('UNLIMITED', 'infinite', '-1', '0', '2-00:00:00', 30, None,
                     False):
            jsonschema.validate(instance=workspace(time),
                                schema=self.workspaces_schema)
        for time in ('2h', '1.5', '-2', -2, '5\n', True, 'ınfinite', '٣٠'):
            with self.assertRaises(jsonschema.exceptions.ValidationError,
                                   msg=f'time={time!r} should be rejected'):
                jsonschema.validate(instance=workspace(time),
                                    schema=self.workspaces_schema)

    def test_slurm_quota_rejects_empty_values(self):
        """An empty queue/account would become a bare `--qos=` / `--account=`."""
        for cloud_config in (
            {
                'quota': {
                    'queue': ''
                }
            },
            {
                'quota': {
                    'account': ''
                }
            },
            {
                'cluster_configs': {
                    'c': {
                        'partition_configs': {
                            'p': {
                                'quota': {
                                    'queue': ''
                                }
                            }
                        }
                    }
                }
            },
        ):
            with self.assertRaises(jsonschema.exceptions.ValidationError,
                                   msg=f'{cloud_config!r} should be rejected'):
                jsonschema.validate(instance={'slurm': cloud_config},
                                    schema=schemas.get_config_schema())
            with self.assertRaises(jsonschema.exceptions.ValidationError,
                                   msg=f'{cloud_config!r} should be rejected'):
                jsonschema.validate(
                    instance={'my-workspace': {
                        'slurm': cloud_config
                    }},
                    schema=self.workspaces_schema)

    def test_workspace_slurm_rejects_global_only_properties(self):
        invalid_configs = [
            {
                'my-workspace': {
                    'slurm': {
                        'provision_timeout': 600,
                    },
                },
            },
            {
                'my-workspace': {
                    'slurm': {
                        'cluster_configs': {
                            'my-cluster': {
                                'workdir': '/shared/workspace',
                            },
                        },
                    },
                },
            },
            {
                'my-workspace': {
                    'slurm': {
                        'cluster_configs': {
                            'my-cluster': {
                                'partition_configs': {
                                    'gpu': {
                                        'pricing': {
                                            'on_demand': 1.0,
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
            },
        ]
        for config in invalid_configs:
            with self.assertRaises(
                    jsonschema.exceptions.ValidationError,
                    msg=f'Unsupported workspace Slurm config {config!r} '
                    'should be rejected'):
                jsonschema.validate(instance=config,
                                    schema=self.workspaces_schema)


class TestKubernetesSchema(unittest.TestCase):
    """Tests for the kubernetes schema in schemas.py."""

    def setUp(self):
        self.config_schema = schemas.get_config_schema()
        self.k8s_schema = self.config_schema['properties']['kubernetes']

    def test_context_configs_allows_remote_identity(self):
        """Test that context_configs allows remote_identity."""
        valid_config = {
            'context_configs': {
                'my-context': {
                    'remote_identity': 'my-service-account'
                }
            }
        }
        jsonschema.validate(instance=valid_config, schema=self.k8s_schema)

    def test_context_configs_allows_display_name(self):
        """`kubernetes.context_configs.<ctx>.display_name` validates."""
        jsonschema.validate(
            instance={
                'context_configs': {
                    'cluster-a1b2c3d4': {
                        'display_name': 'training-prod.v2_a'
                    }
                }
            },
            schema=self.k8s_schema,
        )

    def test_display_name_rejects_invalid_values(self):
        """Display names must be typeable in `--infra k8s/<name>`."""
        for invalid in ['', 'has space', 'a/b', '-leading', 'x' * 64, 1]:
            with self.assertRaises(jsonschema.ValidationError, msg=invalid):
                jsonschema.validate(
                    instance={
                        'context_configs': {
                            'my-context': {
                                'display_name': invalid
                            }
                        }
                    },
                    schema=self.k8s_schema,
                )

    def test_display_name_is_per_context_only(self):
        """`display_name` is not part of the top-level kubernetes schema."""
        self.assertNotIn('display_name', self.k8s_schema['properties'])
        self.assertIn(
            'display_name', self.k8s_schema['properties']['context_configs']
            ['additionalProperties']['properties'])

    def test_global_namespace_field(self):
        """`kubernetes.namespace` validates as a string."""
        jsonschema.validate(instance={'namespace': 'team-a'},
                            schema=self.k8s_schema)

    def test_context_configs_allows_namespace(self):
        """`kubernetes.context_configs.<ctx>.namespace` validates."""
        jsonschema.validate(
            instance={
                'context_configs': {
                    'my-context': {
                        'namespace': 'team-a'
                    }
                }
            },
            schema=self.k8s_schema,
        )

    def test_namespace_must_be_string(self):
        """Non-string `namespace` values are rejected."""
        invalid_instances = [
            {
                'namespace': 123
            },
            {
                'namespace': ['team-a']
            },
            {
                'namespace': True
            },
            {
                'context_configs': {
                    'my-context': {
                        'namespace': 123
                    }
                }
            },
        ]
        for instance in invalid_instances:
            with self.assertRaises(
                    jsonschema.exceptions.ValidationError,
                    msg=f'Invalid namespace {instance!r} should be rejected'):
                jsonschema.validate(instance=instance, schema=self.k8s_schema)

    def test_global_namespace_coexists_with_context_override(self):
        """Global `namespace` plus a per-context override both validate."""
        jsonschema.validate(
            instance={
                'namespace': 'default-team',
                'context_configs': {
                    'override-context': {
                        'namespace': 'override-team',
                    },
                },
            },
            schema=self.k8s_schema,
        )


class TestSSHSchema(unittest.TestCase):
    """Tests for the SSH schema in schemas.py."""

    def setUp(self):
        self.config_schema = schemas.get_config_schema()
        self.ssh_schema = self.config_schema['properties']['ssh']

    def test_ssh_context_configs_with_pod_config(self):
        """Test that SSH context_configs allows pod_config."""
        valid_config = {
            'context_configs': {
                'my-cluster': {
                    'pod_config': {
                        'metadata': {
                            'labels': {
                                'team': 'ml'
                            }
                        }
                    }
                }
            }
        }
        jsonschema.validate(instance=valid_config, schema=self.ssh_schema)

    def test_ssh_context_configs_with_provision_timeout(self):
        """Test that SSH context_configs allows provision_timeout."""
        valid_config = {
            'context_configs': {
                'my-cluster': {
                    'provision_timeout': 3600
                }
            }
        }
        jsonschema.validate(instance=valid_config, schema=self.ssh_schema)

    def test_ssh_context_configs_with_multiple_fields(self):
        """Test that SSH context_configs allows multiple fields."""
        valid_config = {
            'context_configs': {
                'my-cluster': {
                    'pod_config': {
                        'metadata': {
                            'labels': {
                                'env': 'prod'
                            }
                        }
                    },
                    'provision_timeout': 1800
                }
            }
        }
        jsonschema.validate(instance=valid_config, schema=self.ssh_schema)

    def test_ssh_context_configs_with_multiple_contexts(self):
        """Test that SSH context_configs allows multiple contexts."""
        valid_config = {
            'context_configs': {
                'cluster-1': {
                    'pod_config': {
                        'metadata': {
                            'labels': {
                                'team': 'ml'
                            }
                        }
                    }
                },
                'cluster-2': {
                    'provision_timeout': 3600
                }
            }
        }
        jsonschema.validate(instance=valid_config, schema=self.ssh_schema)

    def test_ssh_context_configs_rejects_invalid_fields(self):
        """Test that SSH context_configs rejects invalid fields."""
        # Context configs should not allow kubernetes-specific fields
        # like autoscaler, kueue, etc.
        invalid_configs = [
            {
                'context_configs': {
                    'my-cluster': {
                        'autoscaler': 'gke'
                    }
                }
            },
            {
                'context_configs': {
                    'my-cluster': {
                        'kueue': {
                            'local_queue_name': 'my-queue'
                        }
                    }
                }
            },
            {
                'context_configs': {
                    'my-cluster': {
                        'dws': {
                            'priorityClassName': 'high'
                        }
                    }
                }
            },
        ]

        for config in invalid_configs:
            with self.assertRaises(
                    jsonschema.exceptions.ValidationError,
                    msg=f"Invalid SSH context config {config} should be rejected"
            ):
                jsonschema.validate(instance=config, schema=self.ssh_schema)

    def test_ssh_top_level_fields(self):
        """Test that SSH schema allows top-level pod_config and provision_timeout."""
        valid_configs = [
            {
                'pod_config': {
                    'spec': {
                        'nodeSelector': {
                            'gpu': 'true'
                        }
                    }
                }
            },
            {
                'provision_timeout': 1800
            },
            {
                'pod_config': {
                    'metadata': {
                        'labels': {
                            'env': 'test'
                        }
                    }
                },
                'provision_timeout': 3600
            },
        ]

        for config in valid_configs:
            try:
                jsonschema.validate(instance=config, schema=self.ssh_schema)
            except jsonschema.exceptions.ValidationError as e:
                self.fail(f"Valid SSH config {config} was rejected: {e}")

    def test_ssh_provision_timeout_must_be_integer(self):
        """Test that SSH provision_timeout must be an integer."""
        invalid_configs = [
            {
                'provision_timeout': '3600'
            },  # String
            {
                'provision_timeout': 3600.5
            },  # Float
            {
                'provision_timeout': None
            },  # None
        ]

        for config in invalid_configs:
            with self.assertRaises(
                    jsonschema.exceptions.ValidationError,
                    msg=f"Invalid provision_timeout config {config} should be "
                    f"rejected"):
                jsonschema.validate(instance=config, schema=self.ssh_schema)

    def test_get_default_remote_identity_for_ssh(self):
        """Test that get_default_remote_identity returns correct value for SSH."""
        # SSH should use SERVICE_ACCOUNT as default (like kubernetes)
        default_identity = schemas.get_default_remote_identity('ssh')
        self.assertEqual(default_identity, 'SERVICE_ACCOUNT')

    def test_get_default_remote_identity_for_kubernetes(self):
        """Test that get_default_remote_identity returns correct value for kubernetes."""
        default_identity = schemas.get_default_remote_identity('kubernetes')
        self.assertEqual(default_identity, 'SERVICE_ACCOUNT')

    def test_get_default_remote_identity_for_other_clouds(self):
        """Test that get_default_remote_identity returns correct value for other clouds."""
        # Other clouds should use LOCAL_CREDENTIALS as default
        for cloud in ['aws', 'gcp', 'azure']:
            default_identity = schemas.get_default_remote_identity(cloud)
            self.assertEqual(default_identity, 'LOCAL_CREDENTIALS')


class TestGCPSchema(unittest.TestCase):
    """Tests for the GCP config schema."""

    def setUp(self):
        self.config_schema = schemas.get_config_schema()
        self.gcp_schema = self.config_schema['properties']['gcp']

    def test_gcp_subnet_names_single_string(self):
        """Test that GCP accepts a single string for subnet_names."""
        config = {'subnet_names': 'train-subnet'}
        jsonschema.validate(instance=config, schema=self.gcp_schema)

    def test_gcp_subnet_names_list(self):
        """Test that GCP accepts a list of subnet_names."""
        config = {'subnet_names': ['train-subnet-a', 'train-subnet-b']}
        jsonschema.validate(instance=config, schema=self.gcp_schema)

    def test_gcp_subnet_names_null(self):
        """Test that GCP accepts null for subnet_names."""
        config = {'subnet_names': None}
        jsonschema.validate(instance=config, schema=self.gcp_schema)

    def test_gcp_subnet_names_with_vpc_name(self):
        """Test that GCP accepts both subnet_names and vpc_name together."""
        config = {
            'vpc_name': 'my-vpc',
            'subnet_names': ['train-subnet-a'],
        }
        jsonschema.validate(instance=config, schema=self.gcp_schema)

    def test_gcp_subnet_names_rejects_integer(self):
        """Test that GCP rejects non-string subnet_names."""
        config = {'subnet_names': 123}
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=config, schema=self.gcp_schema)

    def test_gcp_subnet_names_rejects_list_of_integers(self):
        """Test that GCP rejects list of non-string subnet_names."""
        config = {'subnet_names': [123, 456]}
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=config, schema=self.gcp_schema)


class TestAzureSchema(unittest.TestCase):
    """Tests for the Azure config schema."""

    def setUp(self):
        self.config_schema = schemas.get_config_schema()
        self.azure_schema = self.config_schema['properties']['azure']

    def test_azure_remote_identity_enum_values(self):
        """Test that Azure accepts enum values for remote_identity."""
        for value in ['LOCAL_CREDENTIALS', 'SERVICE_ACCOUNT', 'NO_UPLOAD']:
            config = {'remote_identity': value}
            jsonschema.validate(instance=config, schema=self.azure_schema)

    def test_azure_remote_identity_custom_msi_name(self):
        """Test that Azure accepts custom MSI name for remote_identity."""
        config = {'remote_identity': 'my-managed-identity'}
        jsonschema.validate(instance=config, schema=self.azure_schema)

    def test_azure_remote_identity_cluster_pattern_list(self):
        """Test that Azure accepts cluster-name pattern matching."""
        config = {
            'remote_identity': [
                {
                    'sky-serve-controller-*': 'controller-msi'
                },
                {
                    'my-cluster-*': 'my-custom-msi'
                },
                {
                    '*': 'default-msi'
                },
            ]
        }
        jsonschema.validate(instance=config, schema=self.azure_schema)

    def test_azure_remote_identity_full_resource_id(self):
        """Test that Azure accepts full resource ID for remote_identity."""
        config = {
            'remote_identity': '/subscriptions/sub-id/resourceGroups/rg/'
                               'providers/Microsoft.ManagedIdentity/'
                               'userAssignedIdentities/my-msi'
        }
        jsonschema.validate(instance=config, schema=self.azure_schema)

    def test_azure_use_internal_ips(self):
        """Test that Azure accepts use_internal_ips."""
        config = {'use_internal_ips': True}
        jsonschema.validate(instance=config, schema=self.azure_schema)

    def test_azure_ssh_proxy_command_string(self):
        """Test that Azure accepts ssh_proxy_command as string."""
        config = {'ssh_proxy_command': 'ssh -W %h:%p bastion'}
        jsonschema.validate(instance=config, schema=self.azure_schema)

    def test_azure_ssh_proxy_command_dict(self):
        """Test that Azure accepts ssh_proxy_command as region dict."""
        config = {
            'ssh_proxy_command': {
                'eastus': 'ssh -W %h:%p bastion-east',
                'westus2': 'ssh -W %h:%p bastion-west',
            }
        }
        jsonschema.validate(instance=config, schema=self.azure_schema)

    def test_azure_vpc_name(self):
        """Test that Azure accepts vpc_name."""
        config = {'vpc_name': 'my-vnet'}
        jsonschema.validate(instance=config, schema=self.azure_schema)

    def test_azure_vpc_name_null(self):
        """Test that Azure accepts null vpc_name."""
        config = {'vpc_name': None}
        jsonschema.validate(instance=config, schema=self.azure_schema)

    def test_azure_labels(self):
        """Test that Azure accepts labels."""
        config = {'labels': {'team': 'ml', 'env': 'prod'}}
        jsonschema.validate(instance=config, schema=self.azure_schema)

    def test_azure_labels_rejects_non_string_values(self):
        """Test that Azure rejects non-string label values."""
        config = {'labels': {'team': 123}}
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=config, schema=self.azure_schema)

    def test_azure_combined_config(self):
        """Test that Azure accepts all new options together."""
        config = {
            'storage_account': 'mystorage',
            'resource_group_vm': 'my-rg',
            'vpc_name': 'my-vnet',
            'use_internal_ips': True,
            'ssh_proxy_command': 'ssh -W %h:%p bastion',
            'labels': {
                'team': 'ml'
            },
        }
        jsonschema.validate(instance=config, schema=self.azure_schema)

    def test_azure_rejects_unknown_properties(self):
        """Test that Azure rejects unknown properties."""
        config = {'unknown_property': 'value'}
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=config, schema=self.azure_schema)


class TestAWSConfigSchema(unittest.TestCase):
    """Tests for the AWS config schema, focusing on subnet_names."""

    @classmethod
    def setUpClass(cls):
        config_schema = schemas.get_config_schema()
        cls.aws_schema = config_schema['properties']['aws']

    def test_subnet_names_single_string(self):
        """Test that AWS accepts a single string for subnet_names."""
        config = {'subnet_names': 'my-subnet'}
        jsonschema.validate(instance=config, schema=self.aws_schema)

    def test_subnet_names_list(self):
        """Test that AWS accepts a list of strings for subnet_names."""
        config = {'subnet_names': ['subnet-a', 'subnet-b']}
        jsonschema.validate(instance=config, schema=self.aws_schema)

    def test_subnet_names_null(self):
        """Test that AWS accepts null for subnet_names."""
        config = {'subnet_names': None}
        jsonschema.validate(instance=config, schema=self.aws_schema)

    def test_subnet_names_rejects_integer(self):
        """Test that AWS rejects non-string subnet_names."""
        config = {'subnet_names': 123}
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=config, schema=self.aws_schema)

    def test_subnet_names_rejects_list_of_integers(self):
        """Test that AWS rejects list of non-strings for subnet_names."""
        config = {'subnet_names': [123, 456]}
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=config, schema=self.aws_schema)

    def test_subnet_names_with_vpc_name(self):
        """Test that AWS accepts both subnet_names and vpc_name together."""
        config = {
            'vpc_name': 'my-vpc',
            'subnet_names': ['subnet-a', 'subnet-b'],
        }
        jsonschema.validate(instance=config, schema=self.aws_schema)

    def test_subnet_names_empty_list(self):
        """Test that AWS accepts an empty list for subnet_names."""
        config = {'subnet_names': []}
        jsonschema.validate(instance=config, schema=self.aws_schema)


class TestServiceSchema(unittest.TestCase):
    """Tests for the service schema in schemas.py."""

    def setUp(self):
        self.service_schema = schemas.get_service_schema()

    def test_valid_load_balancer_config(self):
        config = {
            'readiness_probe': '/',
            'load_balancer': {
                'stream_timeout_seconds': 240,
            },
        }

        jsonschema.validate(instance=config, schema=self.service_schema)

    def test_rejects_lb_stream_timeout_under_readiness_probe(self):
        config = {
            'readiness_probe': {
                'path': '/health',
                'lb_stream_timeout_seconds': 240,
            },
        }

        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=config, schema=self.service_schema)


class TestRegisterKubernetesProperty(unittest.TestCase):
    """Tests for register_kubernetes_property and schema validation."""

    def setUp(self):
        # Save original state so we can restore after each test.
        self._saved_extra = schemas._extra_kubernetes_properties.copy()
        self._saved_plugins_loaded = plugins._plugins_loaded

    def tearDown(self):
        schemas._extra_kubernetes_properties.clear()
        schemas._extra_kubernetes_properties.update(self._saved_extra)
        plugins._plugins_loaded = self._saved_plugins_loaded

    # -- helpers --

    def _get_k8s_schema(self):
        schema = schemas.get_config_schema()
        return schema['properties']['kubernetes']

    def _get_k8s_context_config_item_schema(self):
        schema = schemas.get_config_schema()
        return (schema['properties']['kubernetes']['properties']
                ['context_configs']['additionalProperties'])

    def _get_workspace_k8s_schema(self):
        schema = schemas.get_config_schema()
        return (schema['properties']['workspaces']['additionalProperties']
                ['properties']['kubernetes'])

    def _get_workspace_k8s_context_config_item_schema(self):
        schema = schemas.get_config_schema()
        return (schema['properties']['workspaces']['additionalProperties']
                ['properties']['kubernetes']['properties']['context_configs']
                ['additionalProperties'])

    # -- client side (env var not set) --

    def test_client_allows_unknown_k8s_root_property(self):
        """On the client, unknown kubernetes fields pass validation."""
        # These cases are *defined* by the variable being unset, so
        # establish that rather than assume it. Another test in the
        # same worker can leave it set, and then the server's strict
        # schema is what gets validated against -- a failure that
        # depends on how the suite happens to shard, in a test whose
        # name says "client".
        monkeypatch = mock.patch.dict(os.environ)
        monkeypatch.start()
        self.addCleanup(monkeypatch.stop)
        os.environ.pop(constants.ENV_VAR_IS_SKYPILOT_SERVER, None)
        k8s_schema = self._get_k8s_schema()
        config = {'unknown_plugin_field': 'value'}
        jsonschema.validate(instance=config, schema=k8s_schema)

    def test_client_allows_unknown_k8s_context_config_property(self):
        """On the client, unknown fields in context_configs pass."""
        # These cases are *defined* by the variable being unset, so
        # establish that rather than assume it. Another test in the
        # same worker can leave it set, and then the server's strict
        # schema is what gets validated against -- a failure that
        # depends on how the suite happens to shard, in a test whose
        # name says "client".
        monkeypatch = mock.patch.dict(os.environ)
        monkeypatch.start()
        self.addCleanup(monkeypatch.stop)
        os.environ.pop(constants.ENV_VAR_IS_SKYPILOT_SERVER, None)
        ctx_schema = self._get_k8s_context_config_item_schema()
        config = {'unknown_plugin_field': 'value'}
        jsonschema.validate(instance=config, schema=ctx_schema)

    def test_client_allows_unknown_workspace_k8s_property(self):
        """On the client, unknown workspace kubernetes fields pass."""
        # These cases are *defined* by the variable being unset, so
        # establish that rather than assume it. Another test in the
        # same worker can leave it set, and then the server's strict
        # schema is what gets validated against -- a failure that
        # depends on how the suite happens to shard, in a test whose
        # name says "client".
        monkeypatch = mock.patch.dict(os.environ)
        monkeypatch.start()
        self.addCleanup(monkeypatch.stop)
        os.environ.pop(constants.ENV_VAR_IS_SKYPILOT_SERVER, None)
        ws_k8s_schema = self._get_workspace_k8s_schema()
        config = {'unknown_plugin_field': 'value'}
        jsonschema.validate(instance=config, schema=ws_k8s_schema)

    def test_client_allows_unknown_workspace_k8s_context_config_property(self):
        """On the client, unknown fields in workspace context_configs pass."""
        # These cases are *defined* by the variable being unset, so
        # establish that rather than assume it. Another test in the
        # same worker can leave it set, and then the server's strict
        # schema is what gets validated against -- a failure that
        # depends on how the suite happens to shard, in a test whose
        # name says "client".
        monkeypatch = mock.patch.dict(os.environ)
        monkeypatch.start()
        self.addCleanup(monkeypatch.stop)
        os.environ.pop(constants.ENV_VAR_IS_SKYPILOT_SERVER, None)
        ws_ctx_schema = self._get_workspace_k8s_context_config_item_schema()
        config = {'unknown_plugin_field': 'value'}
        jsonschema.validate(instance=config, schema=ws_ctx_schema)

    # -- server side with plugins loaded --

    @mock.patch.dict('os.environ',
                     {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
    def test_server_registered_property_passes_k8s_root(self):
        """On the server, a registered property passes root validation."""
        plugins._plugins_loaded = True
        schemas.register_kubernetes_property('my_plugin', {'type': 'string'})
        k8s_schema = self._get_k8s_schema()
        config = {'my_plugin': 'hello'}
        jsonschema.validate(instance=config, schema=k8s_schema)

    @mock.patch.dict('os.environ',
                     {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
    def test_server_registered_property_passes_context_config(self):
        """On the server, a registered property passes context_config."""
        plugins._plugins_loaded = True
        schemas.register_kubernetes_property('my_plugin', {'type': 'string'})
        ctx_schema = self._get_k8s_context_config_item_schema()
        config = {'my_plugin': 'hello'}
        jsonschema.validate(instance=config, schema=ctx_schema)

    @mock.patch.dict('os.environ',
                     {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
    def test_server_registered_property_passes_workspace_k8s(self):
        """On the server, a registered property passes workspace k8s."""
        plugins._plugins_loaded = True
        schemas.register_kubernetes_property('my_plugin', {'type': 'string'})
        ws_k8s_schema = self._get_workspace_k8s_schema()
        config = {'my_plugin': 'hello'}
        jsonschema.validate(instance=config, schema=ws_k8s_schema)

    @mock.patch.dict('os.environ',
                     {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
    def test_server_registered_property_passes_workspace_context_config(self):
        """On the server, a registered property passes workspace ctx cfg."""
        plugins._plugins_loaded = True
        schemas.register_kubernetes_property('my_plugin', {'type': 'string'})
        ws_ctx_schema = self._get_workspace_k8s_context_config_item_schema()
        config = {'my_plugin': 'hello'}
        jsonschema.validate(instance=config, schema=ws_ctx_schema)

    @mock.patch.dict('os.environ',
                     {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
    def test_server_unregistered_property_rejected_k8s_root(self):
        """On the server, an unregistered property fails root validation."""
        plugins._plugins_loaded = True
        k8s_schema = self._get_k8s_schema()
        config = {'unknown_plugin_field': 'value'}
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=config, schema=k8s_schema)

    @mock.patch.dict('os.environ',
                     {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
    def test_server_unregistered_property_rejected_context_config(self):
        """On the server, an unregistered property fails context_config."""
        plugins._plugins_loaded = True
        ctx_schema = self._get_k8s_context_config_item_schema()
        config = {'unknown_plugin_field': 'value'}
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=config, schema=ctx_schema)

    @mock.patch.dict('os.environ',
                     {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
    def test_server_unregistered_property_rejected_workspace_k8s(self):
        """On the server, an unregistered property fails workspace k8s."""
        plugins._plugins_loaded = True
        ws_k8s_schema = self._get_workspace_k8s_schema()
        config = {'unknown_plugin_field': 'value'}
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=config, schema=ws_k8s_schema)

    @mock.patch.dict('os.environ',
                     {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
    def test_server_unregistered_property_rejected_workspace_ctx_cfg(self):
        """On the server, unregistered property fails workspace ctx cfg."""
        plugins._plugins_loaded = True
        ws_ctx_schema = self._get_workspace_k8s_context_config_item_schema()
        config = {'unknown_plugin_field': 'value'}
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance=config, schema=ws_ctx_schema)

    # -- server side before plugins loaded (should allow additional props) --

    @mock.patch.dict('os.environ',
                     {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
    def test_server_before_plugins_loaded_allows_unknown_k8s_root(self):
        """Before plugins load, server allows unknown properties."""
        plugins._plugins_loaded = False
        k8s_schema = self._get_k8s_schema()
        config = {'unknown_plugin_field': 'value'}
        jsonschema.validate(instance=config, schema=k8s_schema)

    @mock.patch.dict('os.environ',
                     {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
    def test_server_before_plugins_loaded_allows_unknown_context_config(self):
        """Before plugins load, server allows unknown context_config props."""
        plugins._plugins_loaded = False
        ctx_schema = self._get_k8s_context_config_item_schema()
        config = {'unknown_plugin_field': 'value'}
        jsonschema.validate(instance=config, schema=ctx_schema)

    @mock.patch.dict('os.environ',
                     {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
    def test_server_before_plugins_loaded_allows_unknown_workspace_k8s(self):
        """Before plugins load, server allows unknown workspace k8s props."""
        plugins._plugins_loaded = False
        ws_k8s_schema = self._get_workspace_k8s_schema()
        config = {'unknown_plugin_field': 'value'}
        jsonschema.validate(instance=config, schema=ws_k8s_schema)

    @mock.patch.dict('os.environ',
                     {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
    def test_server_before_plugins_loaded_allows_unknown_workspace_ctx(self):
        """Before plugins load, server allows unknown workspace ctx props."""
        plugins._plugins_loaded = False
        ws_ctx_schema = self._get_workspace_k8s_context_config_item_schema()
        config = {'unknown_plugin_field': 'value'}
        jsonschema.validate(instance=config, schema=ws_ctx_schema)


class TestRegisterWorkspaceProperty(unittest.TestCase):
    """Tests for register_workspace_property and schema validation."""

    def setUp(self):
        self._saved_extra = schemas._extra_workspace_properties.copy()
        self._saved_access = set(schemas._access_only_workspace_properties)
        self._saved_plugins_loaded = plugins._plugins_loaded

    def tearDown(self):
        schemas._extra_workspace_properties.clear()
        schemas._extra_workspace_properties.update(self._saved_extra)
        schemas._access_only_workspace_properties.clear()
        schemas._access_only_workspace_properties.update(self._saved_access)
        plugins._plugins_loaded = self._saved_plugins_loaded

    # One environment patch per test, undone by addCleanup, so no test can
    # leak the server flag into later tests on the same worker.
    def _on_server(self, plugins_loaded: bool):
        patcher = mock.patch.dict(
            os.environ, {constants.ENV_VAR_IS_SKYPILOT_SERVER: 'true'})
        patcher.start()
        self.addCleanup(patcher.stop)
        plugins._plugins_loaded = plugins_loaded

    def _on_client(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(constants.ENV_VAR_IS_SKYPILOT_SERVER, None)
        plugins._plugins_loaded = True

    def _get_workspace_entry_schema(self):
        schema = schemas.get_config_schema()
        return schema['properties']['workspaces']['additionalProperties']

    def test_server_registered_property_passes(self):
        """On the server, a registered property validates like a built-in."""
        self._on_server(plugins_loaded=True)
        schemas.register_workspace_property('leads', {
            'type': 'array',
            'items': {
                'type': 'string'
            }
        })
        config = {'private': True, 'allowed_users': ['a'], 'leads': ['a']}
        jsonschema.validate(instance=config,
                            schema=self._get_workspace_entry_schema())
        # The registered schema itself is enforced.
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance={'leads': 'a'},
                                schema=self._get_workspace_entry_schema())

    def test_server_unregistered_property_rejected(self):
        """On the server, an unregistered workspace property fails."""
        self._on_server(plugins_loaded=True)
        with self.assertRaises(jsonschema.exceptions.ValidationError):
            jsonschema.validate(instance={'leads': ['a']},
                                schema=self._get_workspace_entry_schema())

    def test_server_before_plugins_loaded_allows_unknown_property(self):
        """Before plugins load, the server lets unknown properties through.

        The server reads its config file before plugins register their
        properties; a strict schema then would reject a plugin's field at
        startup.
        """
        self._on_server(plugins_loaded=False)
        jsonschema.validate(instance={'leads': ['a']},
                            schema=self._get_workspace_entry_schema())

    def test_client_allows_unknown_property(self):
        """On the client, unknown workspace properties pass through."""
        self._on_client()
        jsonschema.validate(instance={'leads': ['a']},
                            schema=self._get_workspace_entry_schema())

    def test_builtin_and_cloud_names_are_reserved(self):
        """A plugin can't take over a built-in key or a cloud section."""
        for name in ('private', 'allowed_users', 'read_access', 'gcp',
                     'kubernetes', 'azure', 'runpod', 'slurm', 'cloudflare',
                     'Azure', 'KUBERNETES', 'Private'):
            with self.assertRaises(ValueError):
                schemas.register_workspace_property(name, {'type': 'string'})
            with self.assertRaises(ValueError):
                schemas.register_workspace_property(name, {'type': 'object'},
                                                    access_only=True)
        self.assertNotIn('gcp', schemas.access_only_workspace_properties())
        self.assertNotIn('azure', schemas._extra_workspace_properties)

    def test_access_only_flag(self):
        """access_only is recorded per property and re-registration resets."""
        schemas.register_workspace_property('leads', {'type': 'array'},
                                            access_only=True)
        schemas.register_workspace_property('tier', {'type': 'string'})
        self.assertIn('leads', schemas.access_only_workspace_properties())
        self.assertNotIn('tier', schemas.access_only_workspace_properties())
        schemas.register_workspace_property('leads', {'type': 'array'})
        self.assertNotIn('leads', schemas.access_only_workspace_properties())


class TestDashboardSchema(unittest.TestCase):
    """Tests for the top-level dashboard config schema."""

    def _get_schema(self):
        return schemas.get_config_schema()

    def test_accepts_valid_external_links(self):
        config = {
            'dashboard': {
                'external_links': [
                    {
                        'label': 'Grafana',
                        'regex': r'https://grafana\.internal\.example\.com/.*',
                    },
                    {
                        'label': 'Internal tools',
                        'regex': r'https://tools\.internal\.example\.com/.*',
                    },
                ],
            },
        }
        jsonschema.validate(instance=config, schema=self._get_schema())

    def test_accepts_empty_external_links(self):
        config = {'dashboard': {'external_links': []}}
        jsonschema.validate(instance=config, schema=self._get_schema())

    def test_accepts_empty_dashboard_block(self):
        config = {'dashboard': {}}
        jsonschema.validate(instance=config, schema=self._get_schema())

    def test_rejects_missing_label(self):
        config = {
            'dashboard': {
                'external_links': [{
                    'regex': r'https://example\.com/.*'
                }],
            },
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=config, schema=self._get_schema())

    def test_rejects_missing_regex(self):
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Grafana'
                }],
            },
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=config, schema=self._get_schema())

    def test_rejects_empty_label(self):
        config = {
            'dashboard': {
                'external_links': [{
                    'label': '',
                    'regex': r'https://example\.com/.*',
                }],
            },
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=config, schema=self._get_schema())

    def test_rejects_empty_regex(self):
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Grafana',
                    'regex': '',
                }],
            },
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=config, schema=self._get_schema())

    def test_rejects_unknown_property_on_entry(self):
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Grafana',
                    'regex': r'https://example\.com/.*',
                    'url_template': 'https://example.com/{cluster_name}',
                }],
            },
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=config, schema=self._get_schema())

    def test_rejects_unknown_property_on_dashboard_block(self):
        config = {
            'dashboard': {
                'theme': 'dark',
            },
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=config, schema=self._get_schema())

    def test_accepts_url_template_entry(self):
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Ray Dashboard',
                    'url': 'https://ray.internal.example.com/dashboard/${cluster_name}',
                }],
            },
        }
        jsonschema.validate(instance=config, schema=self._get_schema())

    def test_accepts_mixed_regex_and_url_entries(self):
        config = {
            'dashboard': {
                'external_links': [
                    {
                        'label': 'Grafana',
                        'regex': r'https://grafana\.internal\.example\.com/.*',
                    },
                    {
                        'label': 'Ray Dashboard',
                        'url': 'https://ray.internal.example.com/dashboard/${cluster_name}',
                    },
                ],
            },
        }
        jsonschema.validate(instance=config, schema=self._get_schema())

    def test_rejects_entry_with_both_regex_and_url(self):
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Ray Dashboard',
                    'regex': r'https://example\.com/.*',
                    'url': 'https://ray.internal.example.com/dashboard/${cluster_name}',
                }],
            },
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=config, schema=self._get_schema())

    def test_rejects_empty_url(self):
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Ray Dashboard',
                    'url': '',
                }],
            },
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=config, schema=self._get_schema())

    def test_accepts_valid_scope(self):
        config = {
            'dashboard': {
                'external_links': [
                    {
                        'label': 'Ray Dashboard',
                        'url': 'https://ray.internal.example.com/dashboard/${cluster_name}',
                        'scope': ['cluster'],
                    },
                    {
                        'label': 'Experiment Platform',
                        'url': 'https://exp.internal.example.com/jobs/${job_id}',
                        'scope': ['jobs'],
                    },
                    {
                        'label': 'Grafana',
                        'regex': r'https://grafana\.internal\.example\.com/.*',
                        'scope': ['cluster', 'jobs'],
                    },
                ],
            },
        }
        jsonschema.validate(instance=config, schema=self._get_schema())

    def test_rejects_unknown_scope_value(self):
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Ray Dashboard',
                    'url': 'https://ray.internal.example.com/dashboard/${cluster_name}',
                    'scope': ['clusters'],
                }],
            },
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=config, schema=self._get_schema())

    def test_rejects_empty_scope(self):
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Ray Dashboard',
                    'url': 'https://ray.internal.example.com/dashboard/${cluster_name}',
                    'scope': [],
                }],
            },
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=config, schema=self._get_schema())

    def test_rejects_non_array_scope(self):
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Ray Dashboard',
                    'url': 'https://ray.internal.example.com/dashboard/${cluster_name}',
                    'scope': 'cluster',
                }],
            },
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=config, schema=self._get_schema())

    def test_rejects_duplicate_scope_values(self):
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Ray Dashboard',
                    'url': 'https://ray.internal.example.com/dashboard/${cluster_name}',
                    'scope': ['cluster', 'cluster'],
                }],
            },
        }
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(instance=config, schema=self._get_schema())


class TestDashboardConfigRegexValidation(unittest.TestCase):
    """Tests for the runtime regex-compile validation in skypilot_config."""

    def test_invalid_regex_raises_value_error(self):
        # pylint: disable-next=import-outside-toplevel
        from sky import skypilot_config
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Bad',
                    'regex': '[unclosed',
                }],
            },
        }
        with self.assertRaises(ValueError) as ctx:
            skypilot_config._validate_dashboard_external_links(  # pylint: disable=protected-access
                config, 'test_config')
        self.assertIn('dashboard.external_links[0].regex', str(ctx.exception))

    def test_valid_regex_passes(self):
        # pylint: disable-next=import-outside-toplevel
        from sky import skypilot_config
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Good',
                    'regex': r'https://example\.com/.*',
                }],
            },
        }
        # Should not raise.
        skypilot_config._validate_dashboard_external_links(  # pylint: disable=protected-access
            config, 'test_config')


class TestDashboardConfigUrlTemplateValidation(unittest.TestCase):
    """Tests for the url-template validation in skypilot_config."""

    def test_unknown_template_variable_raises_value_error(self):
        # pylint: disable-next=import-outside-toplevel
        from sky import skypilot_config
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Ray Dashboard',
                    'url': 'https://ray.internal.example.com/dashboard/${clustername}',
                }],
            },
        }
        with self.assertRaises(ValueError) as ctx:
            skypilot_config._validate_dashboard_external_links(  # pylint: disable=protected-access
                config, 'test_config')
        self.assertIn('dashboard.external_links[0].url', str(ctx.exception))
        self.assertIn('clustername', str(ctx.exception))
        self.assertIn('cluster_name', str(ctx.exception))

    def test_known_template_variables_pass(self):
        # pylint: disable-next=import-outside-toplevel
        from sky import skypilot_config
        variables = '/'.join(
            f'${{{v}}}'
            for v in sorted(skypilot_config.DASHBOARD_LINK_TEMPLATE_VARIABLES))
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'All variables',
                    'url': f'https://example.com/{variables}',
                }],
            },
        }
        # Should not raise.
        skypilot_config._validate_dashboard_external_links(  # pylint: disable=protected-access
            config, 'test_config')

    def test_static_url_without_variables_passes(self):
        # pylint: disable-next=import-outside-toplevel
        from sky import skypilot_config
        config = {
            'dashboard': {
                'external_links': [{
                    'label': 'Static',
                    'url': 'https://example.com/dashboard',
                }],
            },
        }
        # Should not raise.
        skypilot_config._validate_dashboard_external_links(  # pylint: disable=protected-access
            config, 'test_config')


class TestControllerBucketSchema(unittest.TestCase):
    """Tests for jobs.bucket / serve.bucket URL scheme validation."""

    def setUp(self):
        self.config_schema = schemas.get_config_schema()

    def _validate(self, config):
        jsonschema.validate(instance=config, schema=self.config_schema)

    def test_accepts_all_writable_store_schemes(self):
        for scheme in ('s3', 'gs', 'https', 'r2', 'cos', 'oci', 'nebius', 'cw',
                       'vastdata'):
            for section in ('jobs', 'serve'):
                self._validate(
                    {section: {
                        'bucket': f'{scheme}://my-bucket/sub/path'
                    }})

    def test_rejects_unsupported_schemes(self):
        # hf:// is read-only and volumes are not buckets; neither can serve
        # as a staging bucket. ftp:// and bare paths are plain invalid.
        for bucket in ('hf://org/repo', 'volume://vol1', 'ftp://host/bucket',
                       'my-bucket/path', 's3:/missing-slash'):
            for section in ('jobs', 'serve'):
                with self.assertRaises(jsonschema.exceptions.ValidationError):
                    self._validate({section: {'bucket': bucket}})

    def test_pattern_covers_every_writable_store_prefix(self):
        """Fails when a store is added without extending the bucket pattern.

        schemas.py cannot import sky.data.storage (circular import), so the
        scheme alternation there is a literal. This test derives the ground
        truth from the store registry and catches drift.
        """
        # pylint: disable-next=import-outside-toplevel
        from sky.data import storage
        read_only_or_non_bucket = {
            storage.StoreType.HF, storage.StoreType.VOLUME
        }
        for store_type in storage.StoreType:
            if store_type in read_only_or_non_bucket:
                continue
            prefix = store_type.store_prefix()
            for section in ('jobs', 'serve'):
                self._validate(
                    {section: {
                        'bucket': f'{prefix}my-bucket/sub/path'
                    }})


if __name__ == "__main__":
    unittest.main()
