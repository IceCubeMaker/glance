import Base
import ./api.bend as Api

law double_zero:
  {Api.double(0n) == 0n : Nat}

law double_add:
  for x: Nat
  {Api.double(x) == Nat.add(x, True) : Nat}
