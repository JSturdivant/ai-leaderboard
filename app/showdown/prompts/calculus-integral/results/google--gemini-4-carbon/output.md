To evaluate the definite integral
$$\int_0^{\pi/2} \sin^3(x)\cos(x)\,dx$$

we can use the method of $u$-substitution.

**Step 1: Choose a substitution**
Let $u = \sin(x)$. 
Differentiating both sides with respect to $x$ gives:
$$du = \cos(x)\,dx$$

**Step 2: Change the limits of integration**
Substitute the original $x$-limits into $u = \sin(x)$ to find the new $u$-limits:
* When $x = 0$, $u = \sin(0) = 0$.
* When $x = \frac{\pi}{2}$, $u = \sin\left(\frac{\pi}{2}\right) = 1$.

**Step 3: Rewrite and evaluate the integral**
Substitute $u$, $du$, and the new limits into the integral:
$$\int_0^1 u^3\,du$$

Now, find the antiderivative and evaluate it from $0$ to $1$:
$$\left[ \frac{u^4}{4} \right]_0^1 = \frac{1^4}{4} - \frac{0^4}{4} = \frac{1}{4} - 0 = \frac{1}{4}$$

**Answer:**
$$\frac{1}{4}$$
