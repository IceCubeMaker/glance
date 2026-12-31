import Base

def double(x: Nat) -> Nat:
  match x:
    case 0n:
      0n
    case 1n+p:
      2n+double(p)
