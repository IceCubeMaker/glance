import Base
import ./LAWS.bend as Laws
import ./api.bend as Api

def succ_right(a: Nat, +b: Nat) -> {1n+Nat.add(a, b) == Nat.add(a, 1n+b) : Nat}:
  match a:
    case 0n:
      {==}
    case 1n+p:
      %succ_right(p, b) : {2n+Nat.add(p, b) == 1n+_ : Nat}
      {==}

def Laws.double_zero():
  {==}

def double_add_h(+x: Nat) -> {Api.double(x) == Nat.add(x, x) : Nat}:
  match x:
    case 0n:
      {==}
    case 1n+p:
      %succ_right(p, p) : {2n+Api.double(p) == 1n+_ : Nat}
      %double_add_h(p) : {2n+Api.double(p) == 2n+_ : Nat}
      {==}

def Laws.double_add(x):
  double_add_h(x)
