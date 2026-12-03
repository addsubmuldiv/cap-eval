"""YAML loading rules shared by evaluation config and Skill frontmatter."""

import yaml

from .storage import EvalError


class ConfigLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value
                if key.tag != "tag:yaml.org,2002:merge"]
        if len(set(keys)) != len(keys):
            raise EvalError("Configuration contains a duplicate mapping key")
        return super().construct_mapping(node, deep=deep)
