import json
import textwrap
from collections.abc import Generator
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from stacksmith.exceptions import StacksmithConfigError
from stacksmith.inspector import (
    ComponentTypeInfo,
    InputInfo,
    OutputInfo,
    PlanPolicyInfo,
    format_json,
    format_table,
    format_yaml,
    inspect_all,
    inspect_component_type,
)
from stacksmith.introspection import parse_module_variables
from stacksmith.loading import load_config_with_locations
from stacksmith.models import (
    DefaultModuleMapping,
    ModuleMapping,
    ModulePropertySpec,
    TransformSpec,
    ValidationSpec,
)


@contextmanager
def _mock_module_inputs(
    variable_names: set[str], variable_types: dict[str, str] | None = None
) -> Generator[None]:
    with (
        patch(
            "stacksmith.inspector.discover_module_variables",
            return_value=variable_names,
        ),
        patch(
            "stacksmith.inspector.discover_module_variable_types",
            return_value=variable_types or {},
        ),
    ):
        yield


@pytest.fixture
def _simple_mapping() -> ModuleMapping:
    return ModuleMapping(
        description="AWS S3 bucket",
        source={
            "source": "git",
            "data": {
                "repo": "https://github.com/org/terraform-aws-s3.git",
                "ref": "1.0.0",
            },
        },
        auto_inject_inputs=False,
        properties={
            "acl": ModulePropertySpec(mapped_to="bucket_acl"),
        },
        outputs={
            "id": {
                "description": "Stable bucket identifier.",
                "mapped_from": "s3_bucket_id",
                "transform": {
                    "description": "Expose the identifier as an S3 URI.",
                    "jinja": "s3://{{ output.value }}",
                },
            }
        },
    )


@pytest.fixture
def _auto_inject_inputs_mapping() -> ModuleMapping:
    return ModuleMapping(
        description="AWS EC2 instance",
        source={
            "source": "git",
            "data": {
                "repo": "https://github.com/org/terraform-aws-ec2.git",
                "ref": "2.0.0",
            },
        },
        auto_inject_inputs=True,
        properties={
            "tags": ModulePropertySpec(
                description="Tags applied to the instance.",
                validation=ValidationSpec(
                    description="Require approved instance tags.",
                    inline="def validate(value): return True",
                ),
                transform=TransformSpec(
                    description="Merge standard and user-supplied tags.",
                    script={
                        "source": "local",
                        "data": {"path": "scripts/transform_tags.py"},
                    },
                ),
            ),
        },
    )


def test_inspect_component_type_basic(_simple_mapping):
    discovered = {"bucket_name", "bucket_acl", "tags"}
    with _mock_module_inputs(
        discovered,
        {"bucket_name": "string", "bucket_acl": "string", "tags": "map(string)"},
    ):
        result = inspect_component_type("aws_s3_bucket", _simple_mapping)

    assert result.component_type == "aws_s3_bucket"
    assert result.display_name == "AWS S3 bucket"
    assert result.module_source == "https://github.com/org/terraform-aws-s3.git"
    assert result.module_version == "1.0.0"
    assert result.auto_inject_inputs is False

    names = [i.name for i in result.inputs]
    assert "acl" in names
    assert "bucket_name" in names
    assert "tags" in names
    assert {input_.name: input_.type for input_ in result.inputs} == {
        "acl": "string",
        "bucket_name": "string",
        "tags": "map(string)",
    }
    assert result.outputs == [
        OutputInfo(
            name="id",
            module_output="s3_bucket_id",
            description="Stable bucket identifier.",
            transform="inline",
            transform_description="Expose the identifier as an S3 URI.",
        )
    ]


def test_format_json_includes_public_component_outputs():
    results = [
        ComponentTypeInfo(
            component_type="aws_s3_bucket",
            display_name="AWS S3 bucket",
            module_source="https://github.com/org/s3.git",
            module_version="1.0.0",
            auto_inject_inputs=False,
            outputs=[
                OutputInfo(
                    name="id",
                    module_output="s3_bucket_id",
                    description="Stable bucket identifier.",
                    transform="inline",
                    transform_description="Expose the identifier as an S3 URI.",
                )
            ],
        )
    ]

    assert json.loads(format_json(results))["aws_s3_bucket"]["outputs"] == [
        {
            "name": "id",
            "description": "Stable bucket identifier.",
            "auto_exposed": False,
            "module_output": "s3_bucket_id",
            "transform": "inline",
            "transform_description": "Expose the identifier as an S3 URI.",
        }
    ]


def test_inspect_component_type_includes_auto_exposed_outputs(_simple_mapping):
    mapping = _simple_mapping.model_copy(update={"auto_expose_outputs": True})
    with (
        _mock_module_inputs({"bucket_acl"}),
        patch(
            "stacksmith.inspector.discover_module_outputs",
            return_value={"endpoint", "s3_bucket_id"},
        ),
    ):
        result = inspect_component_type("aws_s3_bucket", mapping)

    assert result.auto_expose_outputs is True
    assert result.outputs == [
        OutputInfo(
            name="id",
            module_output="s3_bucket_id",
            description="Stable bucket identifier.",
            transform="inline",
            transform_description="Expose the identifier as an S3 URI.",
        ),
        OutputInfo(
            name="endpoint",
            module_output="endpoint",
            auto_exposed=True,
            note="discovered via introspection",
        ),
    ]


def test_inspect_table_uses_module_description(capsys):
    results = [
        ComponentTypeInfo(
            component_type="aws_s3_bucket",
            display_name="AWS S3 bucket",
            module_source="https://github.com/org/s3.git",
            module_version="1.0.0",
            auto_inject_inputs=False,
            inputs=[],
        )
    ]

    format_table(results, basic=True)
    output = capsys.readouterr().err

    assert "AWS S3 bucket" in output
    assert "aws_s3_bucket" in output


def test_inspect_component_type_maps_property_spec(_simple_mapping):
    with _mock_module_inputs({"bucket_acl", "other"}):
        result = inspect_component_type("aws_s3_bucket", _simple_mapping)

    acl_input = next(i for i in result.inputs if i.name == "acl")
    assert acl_input.mapped_to == "bucket_acl"
    assert acl_input.module_variable == "bucket_acl"


def test_inspect_component_type_auto_inject_inputs_flag(_auto_inject_inputs_mapping):
    discovered = {"instance_type", "tags", "ami"}
    with _mock_module_inputs(discovered):
        result = inspect_component_type("aws_ec2_instance", _auto_inject_inputs_mapping)

    assert result.auto_inject_inputs is True
    ami_input = next(i for i in result.inputs if i.name == "ami")
    assert ami_input.auto_inject_inputs is True
    assert ami_input.note == "discovered via introspection"


def test_inspect_component_type_validation_transform_metadata(
    _auto_inject_inputs_mapping,
):
    with _mock_module_inputs({"tags", "ami"}):
        result = inspect_component_type(
            "aws_ec2_instance",
            _auto_inject_inputs_mapping,
            config_locations={
                (
                    "modules",
                    "aws_ec2_instance",
                    "properties",
                    "tags",
                    "validation",
                ): "config.yaml:10-14",
            },
        )

    tags_input = next(i for i in result.inputs if i.name == "tags")
    assert tags_input.description == "Tags applied to the instance."
    assert tags_input.validation == "config.yaml:10-14"
    assert tags_input.validation_description == "Require approved instance tags."
    assert tags_input.transform == "scripts/transform_tags.py"
    assert tags_input.transform_description == "Merge standard and user-supplied tags."


def test_inspect_component_type_transform_script_path_is_relative(tmp_path):
    config_path = tmp_path / "stacksmith-config.yaml"
    config_path.write_text(
        textwrap.dedent("""
            backend:
                data:
                    type: local
                    path: /tmp/state

            tools:
                tofu:
                    version: "1.8.0"
                terragrunt:
                    version: "1.0.6"

            provider_mappings:
                aws:
                    source:
                        source: registry
                        data:
                            address: "hashicorp/aws"
                            version: "~> 5.0"
                    instances:
                        default:
                            config:
                                data:
                                    region: "us-east-1"

            module_mappings:
                aws_s3_bucket:
                    source:
                        source: git
                        data:
                            repo: https://github.com/org/terraform-aws-s3-bucket.git
                            ref: "1.0.0"
                    properties:
                        bucket_name:
                            transform:
                                script:
                                    source: local
                                    data:
                                        path: scripts/transform_bucket_name.py
            """).strip()
        + "\n",
        encoding="utf-8",
    )
    config, locations = load_config_with_locations([config_path])
    with _mock_module_inputs({"bucket_name"}):
        results = inspect_all(
            config,
            cache_dir=None,
            auth_config=None,
            config_locations=locations,
        )

    bucket_name_input = next(
        inp for result in results for inp in result.inputs if inp.name == "bucket_name"
    )
    assert bucket_name_input.transform == "scripts/transform_bucket_name.py"


def test_inspect_component_type_policy_metadata_renders(tmp_path):
    config_path = tmp_path / "stacksmith-config.yaml"
    config_path.write_text(
        textwrap.dedent("""
            backend:
                data:
                    type: local
                    path: /tmp/state

            tools:
                tofu:
                    version: "1.8.0"
                terragrunt:
                    version: "1.0.6"

            provider_mappings:
                aws:
                    source:
                        source: registry
                        data:
                            address: "hashicorp/aws"
                            version: "~> 5.0"
                    instances:
                        default:
                            config:
                                data:
                                    region: "us-east-1"

            module_mappings:
                aws_s3_bucket:
                    source:
                        source: git
                        data:
                            repo: https://github.com/org/terraform-aws-s3-bucket.git
                            ref: "1.0.0"
                    properties:
                        acl:
                            validation:
                                script:
                                    source: local
                                    data:
                                        path: scripts/policy.py
            """).strip()
        + "\n",
        encoding="utf-8",
    )
    config, locations = load_config_with_locations([config_path])
    with _mock_module_inputs({"acl"}):
        results = inspect_all(
            config,
            cache_dir=None,
            auth_config=None,
            config_locations=locations,
        )

    acl_input = next(
        inp for result in results for inp in result.inputs if inp.name == "acl"
    )
    assert acl_input.validation == "scripts/policy.py"


def test_load_config_with_locations_reports_validation_block(tmp_path):
    config_path = tmp_path / "stacksmith-config.yaml"
    config_path.write_text(
        textwrap.dedent("""
            backend:
                data:
                    type: local
                    path: /tmp/state

            tools:
                tofu:
                    version: "1.8.0"
                terragrunt:
                    version: "1.0.6"

            provider_mappings:
                aws:
                    source:
                        source: registry
                        data:
                            address: "hashicorp/aws"
                            version: "~> 5.0"
                    instances:
                        default:
                            config:
                                data:
                                    region: "us-east-1"

            module_mappings:
                aws_s3_bucket:
                    source:
                        source: git
                        data:
                            repo: "https://github.com/example/s3.git"
                            ref: "1.0.0"
                    properties:
                        tags:
                            validation:
                                inline: |
                                    def validate(value):
                                        return True
            """).strip()
        + "\n",
        encoding="utf-8",
    )
    _, locations = load_config_with_locations([config_path])

    assert (
        "module_mappings",
        "aws_s3_bucket",
        "properties",
        "tags",
        "validation",
    ) in locations
    assert locations[
        ("module_mappings", "aws_s3_bucket", "properties", "tags", "validation")
    ].startswith("stacksmith-config.yaml:")


def test_load_config_with_locations_reports_var_validation_block(tmp_path):
    config_path = tmp_path / "stacksmith-config.yaml"
    config_path.write_text(
        textwrap.dedent("""
            backend:
                data:
                    type: local
                    path: /tmp/state

            tools:
                tofu:
                    version: "1.8.0"
                terragrunt:
                    version: "1.0.6"

            provider_mappings:
                aws:
                    source:
                        source: registry
                        data:
                            address: "hashicorp/aws"
                            version: "~> 5.0"
                    instances:
                        default:
                            config:
                                data:
                                    region: "us-east-1"

            module_mappings:
                aws_s3_bucket:
                    source:
                        source: git
                        data:
                            repo: https://github.com/org/terraform-aws-s3.git
                            ref: "1.0.0"
                    auto_inject_inputs: true
                    properties:
                        bucket_name:
                            mapped_to: bucket

            var_validations:
                aws_region:
                    inline: |
                        def validate(value, **context):
                            return value == "us-east-1"
            """).strip()
        + "\n",
        encoding="utf-8",
    )
    _, locations = load_config_with_locations([config_path])

    assert ("var_validations", "aws_region") in locations
    assert locations[("var_validations", "aws_region")].startswith(
        "stacksmith-config.yaml:"
    )


def test_inspect_component_type_uses_var_validation_script_location(tmp_path):
    config_path = tmp_path / "stacksmith-config.yaml"
    config_path.write_text(
        textwrap.dedent("""
            backend:
                data:
                    type: local
                    path: /tmp/state

            tools:
                tofu:
                    version: "1.8.0"
                terragrunt:
                    version: "1.0.6"

            provider_mappings:
                aws:
                    source:
                        source: registry
                        data:
                            address: "hashicorp/aws"
                            version: "~> 5.0"
                    instances:
                        default:
                            config:
                                data:
                                    region: "us-east-1"

            module_mappings:
                aws_s3_bucket:
                    source:
                        source: git
                        data:
                            repo: https://github.com/org/terraform-aws-s3.git
                            ref: "1.0.0"
                    auto_inject_inputs: true
                    properties:
                        bucket_name:
                            mapped_to: bucket

            var_validations:
                aws_region:
                    script:
                        source: local
                        data:
                            path: scripts/validate_aws_region.py
            """).strip()
        + "\n",
        encoding="utf-8",
    )
    config, locations = load_config_with_locations([config_path])
    with _mock_module_inputs({"aws_region", "bucket_name"}):
        results = inspect_all(
            config,
            cache_dir=None,
            auth_config=None,
            config_locations=locations,
        )

    aws_region_input = None
    for result in results:
        for inp in result.inputs:
            if inp.name == "aws_region":
                aws_region_input = inp
                break
        if aws_region_input:
            break

    assert aws_region_input is not None
    assert aws_region_input.validation is not None
    assert aws_region_input.validation.endswith("scripts/validate_aws_region.py")


def test_inspect_component_type_introspection_failure_raises(_simple_mapping):
    with (
        pytest.raises(
            StacksmithConfigError,
            match="Could not introspect module for aws_s3_bucket: clone failed",
        ),
        patch(
            "stacksmith.inspector.discover_module_variables",
            side_effect=RuntimeError("clone failed"),
        ),
    ):
        inspect_component_type("aws_s3_bucket", _simple_mapping)


def test_inspect_all_filters_by_component_type(sample_config_yaml):
    from stacksmith.loading import load_config

    config = load_config([sample_config_yaml])
    with _mock_module_inputs(set()):
        results = inspect_all(config, component_types=["aws_s3_bucket"])

    assert len(results) == 1
    assert results[0].component_type == "aws_s3_bucket"


def test_inspect_all_unknown_type_raises(sample_config_yaml):
    from stacksmith.loading import load_config

    config = load_config([sample_config_yaml])
    with (
        pytest.raises(StacksmithConfigError, match="not configured"),
        _mock_module_inputs(set()),
    ):
        inspect_all(config, component_types=["nonexistent_type"])


def test_inspect_all_resolves_requested_type_with_default_mapping(sample_config_yaml):
    from stacksmith.loading import load_config

    config = load_config([sample_config_yaml])
    config.default_module_mapping = DefaultModuleMapping.model_validate(
        {
            "source": {
                "source": "git",
                "data": {
                    "repo": (
                        "https://github.com/org/{{ component.type }}"
                        "-{{ component.name }}.git"
                    ),
                    "ref": "latest",
                },
            }
        }
    )

    with _mock_module_inputs(set()):
        results = inspect_all(config, component_types=["convention-service"])

    assert len(results) == 1
    assert results[0].module_source == (
        "https://github.com/org/convention-service-convention-service.git"
    )


def test_inspect_all_no_filter(sample_config_yaml):
    from stacksmith.loading import load_config

    config = load_config([sample_config_yaml])
    with _mock_module_inputs(set()):
        results = inspect_all(config)

    assert len(results) == len(config.module_mappings)
    types = {r.component_type for r in results}
    assert types == set(config.module_mappings.keys())


def test_format_json_basic():
    results = [
        ComponentTypeInfo(
            component_type="aws_s3_bucket",
            display_name="AWS S3 bucket",
            module_source="https://github.com/org/s3.git",
            module_version="1.0.0",
            auto_inject_inputs=False,
            inputs=[
                InputInfo(
                    name="bucket_name",
                    module_variable="bucket_name",
                ),
            ],
        )
    ]
    parsed = json.loads(format_json(results))
    assert "aws_s3_bucket" in parsed
    assert parsed["aws_s3_bucket"]["module_source"] == "https://github.com/org/s3.git"
    assert len(parsed["aws_s3_bucket"]["inputs"]) == 1


def test_format_json_includes_tags():
    results = [
        ComponentTypeInfo(
            component_type="aws_s3_bucket",
            display_name="AWS S3 bucket",
            module_source="https://github.com/org/s3.git",
            module_version="1.0.0",
            auto_inject_inputs=False,
            tags=["storage", "prod"],
            inputs=[],
        )
    ]
    parsed = json.loads(format_json(results))
    assert parsed["aws_s3_bucket"]["tags"] == ["storage", "prod"]


def test_format_json_details_includes_metadata():
    results = [
        ComponentTypeInfo(
            component_type="aws_s3_bucket",
            display_name="AWS S3 bucket",
            module_source="https://github.com/org/s3.git",
            module_version="1.0.0",
            auto_inject_inputs=False,
            inputs=[
                InputInfo(
                    name="acl",
                    module_variable="bucket_acl",
                    type="string",
                    type_source="module",
                    description="S3 object access policy.",
                    mapped_to="bucket_acl",
                    validation="inline",
                    validation_description="Require a supported canned ACL.",
                    transform="transform.py",
                    transform_description="Normalize the ACL value.",
                ),
            ],
        )
    ]
    parsed = json.loads(format_json(results, details=True))
    inp = parsed["aws_s3_bucket"]["inputs"][0]
    assert inp["type"] == "string"
    assert inp["type_source"] == "module"
    assert "declared_type" not in inp
    assert inp["description"] == "S3 object access policy."
    assert inp["validation"] == "inline"
    assert inp["validation_description"] == "Require a supported canned ACL."
    assert inp["transform"] == "transform.py"
    assert inp["transform_description"] == "Normalize the ACL value."
    assert "policy" not in inp


def test_format_json_no_details_omits_metadata():
    results = [
        ComponentTypeInfo(
            component_type="aws_s3_bucket",
            display_name="AWS S3 bucket",
            module_source="https://github.com/org/s3.git",
            module_version="1.0.0",
            auto_inject_inputs=False,
            inputs=[
                InputInfo(
                    name="acl",
                    module_variable="bucket_acl",
                    validation="inline",
                    transform="transform.py",
                ),
            ],
        )
    ]
    parsed = json.loads(format_json(results, details=False))
    inp = parsed["aws_s3_bucket"]["inputs"][0]
    assert "validation" not in inp
    assert "transform" not in inp


def test_format_yaml_produces_valid_yaml():
    import yaml

    results = [
        ComponentTypeInfo(
            component_type="aws_s3_bucket",
            display_name="AWS S3 bucket",
            module_source="https://github.com/org/s3.git",
            module_version="1.0.0",
            auto_inject_inputs=False,
            inputs=[],
        )
    ]
    output = format_yaml(results)
    data = yaml.safe_load(output)
    assert "aws_s3_bucket" in data


def test_format_table_runs_without_error(capsys):
    results = [
        ComponentTypeInfo(
            component_type="aws_s3_bucket",
            display_name="AWS S3 bucket",
            module_source="https://github.com/org/s3.git",
            module_version="1.0.0",
            auto_inject_inputs=True,
            tags=["storage"],
            inputs=[
                InputInfo(
                    name="bucket_name",
                    module_variable="bucket_name",
                    auto_inject_inputs=True,
                ),
            ],
        )
    ]
    format_table(results, details=True)


def test_format_table_includes_tags(capsys):
    results = [
        ComponentTypeInfo(
            component_type="aws_s3_bucket",
            display_name="AWS S3 bucket",
            module_source="https://github.com/org/s3.git",
            module_version="1.0.0",
            auto_inject_inputs=False,
            tags=["storage", "prod"],
            inputs=[],
        )
    ]
    format_table(results, details=True)
    output = capsys.readouterr().err
    assert "Tags:" in output
    assert "storage, prod" in output


def test_format_table_shows_no_for_explicit_outputs(capsys):
    results = [
        ComponentTypeInfo(
            component_type="aws_s3_bucket",
            display_name="AWS S3 bucket",
            module_source="https://github.com/org/s3.git",
            module_version="1.0.0",
            auto_inject_inputs=False,
            outputs=[
                OutputInfo(
                    name="id",
                    module_output="bucket_id",
                )
            ],
        )
    ]

    format_table(results, details=True)

    output = capsys.readouterr().err
    assert "Auto-Expose Outputs" in output
    assert "no" in output


def test_format_table_basic_mode_and_plan_validations(capsys):
    results = [
        ComponentTypeInfo(
            component_type="aws_s3_bucket",
            display_name="AWS S3 bucket",
            module_source="https://github.com/org/s3.git",
            module_version="1.0.0",
            auto_inject_inputs=False,
            inputs=[
                InputInfo(
                    name="bucket_name",
                    module_variable="bucket_name",
                    validation="config.yaml:10-12",
                    transform="scripts/transform.py",
                ),
            ],
        )
    ]
    plan_validations = [
        PlanPolicyInfo(
            name="ec2_requires_imdsv2",
            description="Ensure all EC2 instances require IMDSv2 tokens.",
            location="scripts/validate_ec2_requires_imdsv2.py",
        )
    ]

    format_table(results, basic=True, plan_validations=plan_validations)
    output = capsys.readouterr().err

    assert "Input" in output
    assert "Validation" in output
    assert "Transform" in output
    assert "Mapped To" not in output
    assert "Auto-Inject Inputs" not in output
    assert "Plan Policies" not in output


def test_format_table_shows_plan_validations(capsys):
    results = [
        ComponentTypeInfo(
            component_type="aws_s3_bucket",
            display_name="AWS S3 bucket",
            module_source="https://github.com/org/s3.git",
            module_version="1.0.0",
            auto_inject_inputs=False,
            inputs=[],
        )
    ]
    plan_validations = [
        PlanPolicyInfo(
            name="ec2_requires_imdsv2",
            description="Ensure all EC2 instances require IMDSv2 tokens.",
            location="scripts/validate_ec2_requires_imdsv2.py",
        )
    ]

    format_table(results, plan_validations=plan_validations)
    output = capsys.readouterr().err

    assert "Plan Policies" in output
    assert "ec2_requires_imdsv2" in output
    assert "IMDSv2" in output


# .tf.json introspection


def test_parse_module_variables_tf_json(tmp_path):
    tf_json = tmp_path / "variables.tf.json"
    tf_json.write_text(
        json.dumps(
            {
                "variable": {
                    "instance_type": {"default": "t3.micro"},
                    "ami": {},
                }
            }
        )
    )
    result = parse_module_variables(tmp_path)
    assert result == {"instance_type", "ami"}


def test_parse_module_variables_mixed_tf_and_json(tmp_path):
    hcl_content = 'variable "region" {\n  default = "us-east-1"\n}\n'
    (tmp_path / "vars.tf").write_text(hcl_content)
    tf_json = tmp_path / "extra.tf.json"
    tf_json.write_text(
        json.dumps(
            {
                "variable": {
                    "environment": {},
                }
            }
        )
    )
    result = parse_module_variables(tmp_path)
    assert "region" in result
    assert "environment" in result


def test_parse_module_variables_tf_json_list_format(tmp_path):
    tf_json = tmp_path / "variables.tf.json"
    tf_json.write_text(
        json.dumps(
            {
                "variable": [
                    {"name": {"type": "string"}},
                    {"count": {"default": 1}},
                ]
            }
        )
    )
    result = parse_module_variables(tmp_path)
    assert result == {"name", "count"}


def test_parse_module_variables_tf_json_malformed(tmp_path):
    tf_json = tmp_path / "bad.tf.json"
    tf_json.write_text("not valid json")
    result = parse_module_variables(tmp_path)
    assert result == set()


@pytest.mark.parametrize(
    ("property_config", "module_type", "expected"),
    [
        (
            {
                "type": "bool",
                "transform": {"inline": "def transform(value: str) -> bool: ..."},
            },
            "number",
            ("string", "declared"),
        ),
        (
            {
                "transform": {
                    "inline": "def transform(value: 'dict[str, int] | None', /): ..."
                }
            },
            "string",
            ("map(number)", "declared"),
        ),
        (
            {
                "type": " string ",
                "transform": {"inline": "def transform(value: Any): ..."},
            },
            "bool",
            ("string", "declared"),
        ),
        (
            {"type": "string", "transform": {"inline": "def transform(value:"}},
            "number",
            ("string", "declared"),
        ),
        (
            {"type": "string", "transform": {"jinja": "{{ property.value }}"}},
            "number",
            ("string", "declared"),
        ),
        ({"type": "string"}, "number", ("string", "declared")),
        ({}, "string", ("string", "module")),
        ({}, None, ("any", "module")),
        (
            {"default": ["one"], "transform": {"jinja": "{{ property.value }}"}},
            "map(string)",
            ("any", "inferred"),
        ),
        (
            {"default": [1], "transform": {"jinja": "{{ property.value }}"}},
            "list(string)",
            ("list(string)", "inferred"),
        ),
        (
            {"default": True, "transform": {"jinja": "{{ property.value }}"}},
            "number",
            ("any", "inferred"),
        ),
        (
            {"transform": {"inline": "def transform(value): ..."}},
            "bool",
            ("bool", "inferred"),
        ),
        (
            {
                "default": None,
                "transform": {"inline": "def transform(value: str | int): ..."},
            },
            "bool",
            ("bool", "inferred"),
        ),
    ],
)
def test_catalog_property_type_precedence(
    _simple_mapping, property_config, module_type, expected
):
    _simple_mapping.properties["acl"] = ModulePropertySpec(
        mapped_to="bucket_acl", **property_config
    )
    with _mock_module_inputs(
        {"bucket_acl", "untyped"}, {"bucket_acl": module_type} if module_type else {}
    ):
        result = inspect_component_type("aws_s3_bucket", _simple_mapping)

    assert {item.name: (item.type, item.type_source) for item in result.inputs} == {
        "acl": expected,
        "untyped": ("any", "module"),
    }


def test_catalog_reads_python_script_without_running_it(_simple_mapping, tmp_path):
    script = tmp_path / "transform.py"
    marker = tmp_path / "executed"
    script.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        "def transform(value: list[str]) -> int: ...\n"
    )
    _simple_mapping.properties["acl"].transform = TransformSpec(
        script={"source": "local", "data": {"path": str(script)}}
    )

    with _mock_module_inputs({"bucket_acl"}, {"bucket_acl": "number"}):
        result = inspect_component_type("aws_s3_bucket", _simple_mapping)
        assert (result.inputs[0].type, result.inputs[0].type_source) == (
            "list(string)",
            "declared",
        )
        assert not marker.exists()

        script.unlink()
        result = inspect_component_type("aws_s3_bucket", _simple_mapping)
        assert (result.inputs[0].type, result.inputs[0].type_source) == (
            "number",
            "inferred",
        )


@pytest.mark.parametrize("basic", [False, True])
def test_catalog_shows_type_and_source_in_all_formats(_simple_mapping, capsys, basic):
    import yaml

    with _mock_module_inputs({"bucket_acl"}, {"bucket_acl": "string"}):
        result = inspect_component_type("aws_s3_bucket", _simple_mapping)

    for formatter in (format_json, format_yaml):
        entry = yaml.safe_load(formatter([result], details=not basic))["aws_s3_bucket"][
            "inputs"
        ][0]
        assert entry["type"] == "string"
        assert entry["type_source"] == "module"

    format_table([result], details=not basic, basic=basic)
    output = capsys.readouterr().err
    assert "Source" in output
    assert "string" in output
    assert "module" in output
