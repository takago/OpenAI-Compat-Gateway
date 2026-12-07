import ast
import math
import operator

OPS = {ast.Add:operator.add, ast.Sub:operator.sub, ast.Mult:operator.mul, ast.Div:operator.truediv, ast.FloorDiv:operator.floordiv, ast.Mod:operator.mod, ast.Pow:operator.pow}
FUNCTIONS = {name:getattr(math,name) for name in ('sqrt','sin','cos','tan','asin','acos','atan','log','log10','log2','exp','floor','ceil','fabs','degrees','radians')}
FUNCTIONS['abs']=abs

def evaluate(expression):
    if len(expression)>256: raise ValueError('Expression too long')
    tree=ast.parse(expression,mode='eval')
    if sum(1 for _ in ast.walk(tree))>80: raise ValueError('Expression too complex')
    def bounded(v):
        if type(v) not in (int,float) or abs(v)>1e100 or not math.isfinite(v): raise ValueError('Numeric result out of range')
        return v
    def visit(n):
        if isinstance(n,ast.Constant): return bounded(n.value)
        if isinstance(n,ast.Name) and n.id in ('pi','e','tau'): return getattr(math,n.id)
        if isinstance(n,ast.UnaryOp) and type(n.op) in (ast.UAdd,ast.USub): return bounded(visit(n.operand)*(1 if isinstance(n.op,ast.UAdd) else -1))
        if isinstance(n,ast.BinOp) and type(n.op) in OPS:
            a,b=visit(n.left),visit(n.right)
            if isinstance(n.op,ast.Pow) and abs(b)>100: raise ValueError('Exponent too large')
            return bounded(OPS[type(n.op)](a,b))
        if isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id in FUNCTIONS and not n.keywords and 1<=len(n.args)<=2:
            return bounded(FUNCTIONS[n.func.id](*(visit(a) for a in n.args)))
        raise ValueError('Unsupported expression')
    return visit(tree.body)

async def calculate(args, settings):
    return {'expression':args['expression'],'result':evaluate(args['expression'])}
