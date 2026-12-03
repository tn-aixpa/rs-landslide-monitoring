import os

import digitalhub as dh

project_name = os.environ["PROJECT_NAME"]

project = dh.get_project(project_name)

def function_exists(function_name:str) -> bool:
    return function_name in [f.metadata.name for f in project.functions]

if function_exists("product_initial_aggregates"):
    function = project.get_function("product_initial_aggregates")
else:
    function = project.new_function(
        python_version='PYTHON3_10',
        name="product_initial_aggregates",
        kind="python",
        code_src="produce_initial_aggregates.py",
        handler="main"
    )


function.run(
    action="job",
    inputs={},
    resources={"cpu": "1", "mem":"1Gi"},
    parameters={
        "data_dir": "/data",
        "output_dir": "/data"
    },
    volumes = [{
        "volume_type": "empty_dir",    
        "name": "my-empty-dir",
        "mount_path": "/data",
        "spec": {"size_limit": "1Gi"}
    }]
)
