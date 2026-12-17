"""Compile parsed routes to plain asynchronous Python without interpolating user text."""

import ast


def emit(spec):
    indexes = {key: i for i, key in enumerate(spec["steps"])}
    tree = ast.parse("""async def run(ctx, task):
    step = 0
    while True:
        pass
""")
    main = tree.body.pop()
    main.body[0].value = ast.Constant(indexes[spec["start"]])
    loop = main.body.pop()
    loop.body = []
    for key, step in spec["steps"].items():
        i = indexes[key]
        func = ast.parse("""async def stage(ctx, text):
    return await ctx.consult(None, None, text)
""").body[0]
        func.name = f"_step_{i}"
        call = func.body[0].value.value
        call.func.attr = "run" if step["kind"] == "order" else "consult"
        call.args[:2] = [ast.Constant(key), ast.Constant(step["role"])]
        tree.body.append(func)
        counter = f"remaining_{i}"
        main.body.append(
            ast.Assign([ast.Name(counter, ast.Store())], ast.Constant(step.get("limit", 32)))
        )
        block = ast.parse(f"""if step == {i}:
    if {counter} <= 0:
        extension = await ctx.extend({i})
    {counter} -= 1
    choice, task = await _step_{i}(ctx, task)
""").body[0]
        for choice, target in step["choices"].items():
            branch = ast.parse("if choice == None: return task").body[0]
            branch.test.comparators = [ast.Constant(choice)]
            if target != "$end":
                branch.body = [
                    ast.Assign([ast.Name("step", ast.Store())], ast.Constant(indexes[target])),
                    ast.Continue(),
                ]
            block.body.append(branch)
        block.body.append(ast.parse("raise ValueError('unknown choice')").body[0])
        loop.body.append(block)
    main.body.append(loop)
    tree.body.append(main)
    return (ast.unparse(ast.fix_missing_locations(tree)) + "\n").encode()
